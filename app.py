import os, sqlite3, secrets, smtplib, json, urllib.request, re
from email.message import EmailMessage
from datetime import datetime, timedelta
from functools import wraps
from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from werkzeug.security import generate_password_hash, check_password_hash
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'))
except ImportError:
    pass

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get('DB_PATH', os.path.join(ROOT, 'quiz.db'))
app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'change-this-secret-before-deployment-' + secrets.token_hex(8))


def conn():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    return c

def rows(sql, args=()):
    with conn() as c:
        return [dict(x) for x in c.execute(sql, args).fetchall()]

def run(sql, args=()):
    with conn() as c:
        cur = c.execute(sql, args)
        return cur.lastrowid

def stamp(): return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

SCHEMA = '''
CREATE TABLE IF NOT EXISTS teachers(id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT);
CREATE TABLE IF NOT EXISTS students(id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT, phone TEXT, class_name TEXT);
CREATE TABLE IF NOT EXISTS quizzes(id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT DEFAULT '', minutes INTEGER DEFAULT 20, created_at TEXT);
CREATE TABLE IF NOT EXISTS questions(id INTEGER PRIMARY KEY, quiz_id INTEGER NOT NULL, position INTEGER, text TEXT NOT NULL, a TEXT NOT NULL, b TEXT NOT NULL, c TEXT NOT NULL, d TEXT NOT NULL, correct TEXT NOT NULL, explanation TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS assignments(id INTEGER PRIMARY KEY, quiz_id INTEGER NOT NULL, student_id INTEGER NOT NULL, token TEXT UNIQUE NOT NULL, assigned_at TEXT, due_at TEXT, UNIQUE(quiz_id,student_id));
CREATE TABLE IF NOT EXISTS submissions(id INTEGER PRIMARY KEY, assignment_id INTEGER UNIQUE NOT NULL, answers TEXT NOT NULL, score INTEGER NOT NULL, total INTEGER NOT NULL, submitted_at TEXT);
'''
def init_db():
    with conn() as c:
        c.executescript(SCHEMA)
        if not c.execute('SELECT id FROM teachers LIMIT 1').fetchone():
            c.execute('INSERT INTO teachers(username,password_hash) VALUES(?,?)', (os.getenv('TEACHER_USER','teacher'), generate_password_hash(os.getenv('TEACHER_PASS','teacher123'))))
        if not c.execute('SELECT id FROM students LIMIT 1').fetchone():
            c.executemany('INSERT INTO students(name,email,phone,class_name) VALUES(?,?,?,?)', [
                ('Asha','asha@example.com','9000000001','Class 8'),('Ravi','ravi@example.com','9000000002','Class 8'),('Meena','meena@example.com','9000000003','Class 9')])

def teacher_required(fn):
    @wraps(fn)
    def inner(*a, **kw):
        if not session.get('teacher'): return jsonify(error='Please log in as a teacher.'), 401
        return fn(*a, **kw)
    return inner

def validate_questions(qs):
    if not isinstance(qs,list) or not qs: return 'Add at least one question.'
    for i,q in enumerate(qs,1):
        if not all(str(q.get(k,'')).strip() for k in ('text','a','b','c','d')): return f'Question {i}: enter the question and all four options.'
        if q.get('correct') not in ('A','B','C','D'): return f'Question {i}: select the correct option.'
    return None


def normalise_ai_questions(content):
    """Accept common Ollama/Qwen JSON shapes and convert them to the app's MCQ schema."""
    if isinstance(content, dict):
        for key in ("questions", "items", "data", "results"):
            if isinstance(content.get(key), list):
                content = content[key]
                break
        else:
            # Some models return a single question object or wrap it under a topic name.
            if any(k in content for k in ("text", "question", "prompt")):
                content = [content]
            elif len(content) == 1 and isinstance(next(iter(content.values())), (dict, list)):
                nested = next(iter(content.values()))
                content = nested if isinstance(nested, list) else [nested]
            else:
                content = []

    if not isinstance(content, list):
        return []

    normalised = []
    for item in content:
        if not isinstance(item, dict):
            continue

        question_text = item.get("text") or item.get("question") or item.get("prompt") or ""
        raw_options = item.get("options") or item.get("choices")

        if isinstance(raw_options, dict):
            opts = [
                raw_options.get("A") or raw_options.get("a") or raw_options.get("option_a") or "",
                raw_options.get("B") or raw_options.get("b") or raw_options.get("option_b") or "",
                raw_options.get("C") or raw_options.get("c") or raw_options.get("option_c") or "",
                raw_options.get("D") or raw_options.get("d") or raw_options.get("option_d") or "",
            ]
        elif isinstance(raw_options, list):
            opts = list(raw_options[:4])
        else:
            opts = [
                item.get("a") or item.get("option_a") or item.get("option1") or "",
                item.get("b") or item.get("option_b") or item.get("option2") or "",
                item.get("c") or item.get("option_c") or item.get("option3") or "",
                item.get("d") or item.get("option_d") or item.get("option4") or "",
            ]

        while len(opts) < 4:
            opts.append("")

        raw_correct = (
            item.get("correct") or item.get("correct_answer") or
            item.get("correctAnswer") or item.get("answer") or
            item.get("correct_option") or item.get("correctOption") or ""
        )
        correct_text = str(raw_correct).strip()
        match = re.match(r"^\s*(?:option\s*)?([A-D])(?:\s*[\)\].:\-]|$)", correct_text, re.I)
        if match:
            correct = match.group(1).upper()
        else:
            correct = ""
            for index, option in enumerate(opts[:4]):
                if correct_text and str(option).strip().casefold() == correct_text.casefold():
                    correct = "ABCD"[index]
                    break

        normalised.append({
            "text": str(question_text).strip(),
            "a": str(opts[0]).strip(),
            "b": str(opts[1]).strip(),
            "c": str(opts[2]).strip(),
            "d": str(opts[3]).strip(),
            "correct": correct,
            "explanation": str(item.get("explanation") or item.get("reason") or item.get("solution") or "").strip(),
        })

    return normalised


def parse_ollama_json(response_text):
    """Parse JSON even when the model surrounds it with Markdown fences or extra text."""
    text_value = (response_text or "").strip()
    text_value = re.sub(r"^```(?:json)?\s*", "", text_value, flags=re.I)
    text_value = re.sub(r"\s*```$", "", text_value)
    try:
        return json.loads(text_value)
    except json.JSONDecodeError:
        # Try the outermost JSON object/array if explanatory text was added.
        starts = [p for p in (text_value.find("["), text_value.find("{")) if p >= 0]
        if not starts:
            raise
        start = min(starts)
        end = max(text_value.rfind("]"), text_value.rfind("}"))
        if end < start:
            raise
        return json.loads(text_value[start:end + 1])

def send_email(student, quiz, link):
    host=os.getenv('SMTP_HOST'); user=os.getenv('SMTP_USER'); password=os.getenv('SMTP_PASSWORD')
    if not (host and user and password and student.get('email')): return False, 'Email not configured or student has no email.'
    msg=EmailMessage(); msg['Subject']=f'Quiz assigned: {quiz["title"]}'; msg['From']=os.getenv('SMTP_FROM',user); msg['To']=student['email']
    msg.set_content(f"Hello {student['name']},\n\nYour teacher assigned: {quiz['title']}\nOpen your quiz here:\n{link}\n\nGood luck!")
    try:
        with smtplib.SMTP(host,int(os.getenv('SMTP_PORT','587')),timeout=20) as s:
            s.starttls(); s.login(user,password); s.send_message(msg)
        return True, 'Email sent.'
    except Exception as e: return False, str(e)

def send_sms(student, quiz, link):
    hook=os.getenv('POWER_AUTOMATE_URL')
    if not (hook and student.get('phone')): return False, 'SMS webhook not configured or student has no phone.'
    payload=json.dumps({'to':student['phone'],'student':student['name'],'quiz':quiz['title'],'link':link}).encode()
    req=urllib.request.Request(hook,data=payload,headers={'Content-Type':'application/json'},method='POST')
    try:
        with urllib.request.urlopen(req,timeout=20) as r: return 200 <= r.status < 300, f'Webhook returned {r.status}.'
    except Exception as e: return False, str(e)

@app.get('/')
def index(): return render_template('dashboard.html')
@app.get('/student/<token>')
def student_page(token):
    a=rows('SELECT id FROM assignments WHERE token=?',(token,))
    if not a: return 'Quiz link not found.',404
    return render_template('student.html', token=token)
@app.get('/api/me')
def me(): return jsonify(logged_in=bool(session.get('teacher')), username=session.get('teacher'))
@app.post('/api/login')
def login():
    d=request.get_json(force=True); t=rows('SELECT * FROM teachers WHERE username=?',(d.get('username',''),))
    if t and check_password_hash(t[0]['password_hash'],d.get('password','')):
        session['teacher']=t[0]['username']; return jsonify(ok=True)
    return jsonify(error='Incorrect username or password.'),401
@app.post('/api/logout')
def logout(): session.clear(); return jsonify(ok=True)

@app.get('/api/students')
@teacher_required
def get_students(): return jsonify(rows('SELECT * FROM students ORDER BY class_name,name'))
@app.post('/api/students')
@teacher_required
def add_student():
    d=request.get_json(force=True); name=(d.get('name') or '').strip()
    if not name: return jsonify(error='Student name is required.'),400
    sid=run('INSERT INTO students(name,email,phone,class_name) VALUES(?,?,?,?)',(name,d.get('email','').strip(),d.get('phone','').strip(),d.get('class_name','').strip()))
    return jsonify(ok=True,id=sid)
@app.delete('/api/students/<int:sid>')
@teacher_required
def del_student(sid):
    run('DELETE FROM students WHERE id=?',(sid,)); return jsonify(ok=True)

@app.get('/api/quizzes')
@teacher_required
def get_quizzes():
    qs=rows('SELECT * FROM quizzes ORDER BY id DESC')
    for q in qs:
        q['question_count']=rows('SELECT COUNT(*) n FROM questions WHERE quiz_id=?',(q['id'],))[0]['n']
        q['assigned_count']=rows('SELECT COUNT(*) n FROM assignments WHERE quiz_id=?',(q['id'],))[0]['n']
        q['submitted_count']=rows('SELECT COUNT(*) n FROM submissions s JOIN assignments a ON a.id=s.assignment_id WHERE a.quiz_id=?',(q['id'],))[0]['n']
    return jsonify(qs)
@app.post('/api/quizzes')
@teacher_required
def create_quiz():
    d=request.get_json(force=True); title=(d.get('title') or '').strip(); qs=d.get('questions') or []; minutes=int(d.get('minutes') or 20)
    err=validate_questions(qs)
    if not title or err: return jsonify(error=err or 'Quiz title is required.'),400
    if not 1<=minutes<=1440: return jsonify(error='Time limit must be 1 to 1440 minutes.'),400
    qid=run('INSERT INTO quizzes(title,description,minutes,created_at) VALUES(?,?,?,?)',(title,d.get('description',''),minutes,stamp()))
    for i,q in enumerate(qs,1): run('INSERT INTO questions(quiz_id,position,text,a,b,c,d,correct,explanation) VALUES(?,?,?,?,?,?,?,?,?)',(qid,i,q['text'].strip(),q['a'].strip(),q['b'].strip(),q['c'].strip(),q['d'].strip(),q['correct'],q.get('explanation','').strip()))
    return jsonify(ok=True,id=qid)
@app.get('/api/quizzes/<int:qid>')
@teacher_required
def quiz_detail(qid):
    q=rows('SELECT * FROM quizzes WHERE id=?',(qid,))
    if not q:return jsonify(error='Quiz not found.'),404
    return jsonify(quiz=q[0],questions=rows('SELECT * FROM questions WHERE quiz_id=? ORDER BY position',(qid,)))
@app.post('/api/quizzes/<int:qid>/assign')
@teacher_required
def assign(qid):
    d=request.get_json(force=True); ids=d.get('student_ids') or []; channels=d.get('channels') or ['email']
    quiz=rows('SELECT * FROM quizzes WHERE id=?',(qid,))
    if not quiz:return jsonify(error='Quiz not found.'),404
    if not ids:return jsonify(error='Select at least one student.'),400
    result=[]; base=os.getenv('PUBLIC_BASE_URL','http://127.0.0.1:5000').rstrip('/')
    for sid in ids:
        st=rows('SELECT * FROM students WHERE id=?',(sid,))
        if not st: continue
        existing=rows('SELECT * FROM assignments WHERE quiz_id=? AND student_id=?',(qid,sid))
        token=existing[0]['token'] if existing else secrets.token_urlsafe(24)
        aid=existing[0]['id'] if existing else run('INSERT INTO assignments(quiz_id,student_id,token,assigned_at,due_at) VALUES(?,?,?,?,?)',(qid,sid,token,stamp(),(datetime.now()+timedelta(minutes=quiz[0]['minutes'])).strftime('%Y-%m-%d %H:%M:%S')))
        link=f'{base}/student/{token}'
        outcomes=[]
        for channel in channels:
            if channel=='email': ok,msg=send_email(st[0],quiz[0],link)
            elif channel=='sms': ok,msg=send_sms(st[0],quiz[0],link)
            else: ok,msg=False,'Unknown delivery channel.'
            outcomes.append({'channel':channel,'sent':ok,'message':msg})
        result.append({'student':st[0]['name'],'link':link,'outcomes':outcomes})
    return jsonify(ok=True,results=result)
@app.get('/api/reports/<int:qid>')
@teacher_required
def report(qid):
    quiz=rows('SELECT * FROM quizzes WHERE id=?',(qid,))
    if not quiz:return jsonify(error='Quiz not found.'),404
    total=rows('SELECT COUNT(*) n FROM questions WHERE quiz_id=?',(qid,))[0]['n']; out=[]
    students=rows('SELECT s.*,a.id assignment_id,a.assigned_at,sub.score,sub.total,sub.submitted_at FROM assignments a JOIN students s ON s.id=a.student_id LEFT JOIN submissions sub ON sub.assignment_id=a.id WHERE a.quiz_id=? ORDER BY s.class_name,s.name',(qid,))
    for s in students:
        out.append({'name':s['name'],'email':s['email'],'phone':s['phone'],'class_name':s['class_name'],'score':s['score'],'total':s['total'] or total,'submitted_at':s['submitted_at'],'status':'Submitted' if s['submitted_at'] else 'Pending'})
    scores=[x['score'] for x in out if x['score'] is not None]
    return jsonify(quiz=quiz[0],rows=out,summary={'assigned':len(out),'submitted':len(scores),'pending':len(out)-len(scores),'average':round(sum(scores)/len(scores),2) if scores else 0,'total_questions':total})

@app.get('/api/student/<token>')
def student_quiz(token):
    a=rows('SELECT a.*,s.name student_name,q.title,q.description,q.minutes,q.id quiz_id,sub.id submission_id,sub.score,sub.total,sub.submitted_at FROM assignments a JOIN students s ON s.id=a.student_id JOIN quizzes q ON q.id=a.quiz_id LEFT JOIN submissions sub ON sub.assignment_id=a.id WHERE a.token=?',(token,))
    if not a:return jsonify(error='This quiz link is invalid.'),404
    assignment=a[0]; questions=rows('SELECT id,position,text,a,b,c,d FROM questions WHERE quiz_id=? ORDER BY position',(assignment['quiz_id'],))
    if assignment['submission_id']:
        review=rows('SELECT * FROM questions WHERE quiz_id=? ORDER BY position',(assignment['quiz_id'],))
        answers=json.loads(rows('SELECT answers FROM submissions WHERE assignment_id=?',(assignment['id'],))[0]['answers'])
        for q in review:
            q['selected']=answers.get(str(q['id'])); q['is_correct']=q['selected']==q['correct']
        assignment['review']=review
    return jsonify(assignment=assignment,questions=questions)
@app.post('/api/student/<token>/submit')
def submit(token):
    d=request.get_json(force=True); a=rows('SELECT * FROM assignments WHERE token=?',(token,))
    if not a:return jsonify(error='Invalid quiz link.'),404
    a=a[0]
    if rows('SELECT id FROM submissions WHERE assignment_id=?',(a['id'],)):return jsonify(error='This quiz has already been submitted.'),409
    if a.get('due_at') and datetime.now() > datetime.strptime(a['due_at'], '%Y-%m-%d %H:%M:%S'):
        return jsonify(error='The time limit for this quiz has expired. Please contact your teacher.'), 403
    qs=rows('SELECT * FROM questions WHERE quiz_id=? ORDER BY position',(a['quiz_id'],)); answers=d.get('answers') or {}; score=0; clean={}
    for q in qs:
        selected=answers.get(str(q['id']))
        if selected not in ('A','B','C','D'): selected=None
        clean[str(q['id'])]=selected
        if selected==q['correct']: score+=1
    run('INSERT INTO submissions(assignment_id,answers,score,total,submitted_at) VALUES(?,?,?,?,?)',(a['id'],json.dumps(clean),score,len(qs),stamp()))
    return jsonify(ok=True,score=score,total=len(qs))

@app.post('/api/ai/generate')
@teacher_required
def ai_generate():
    d = request.get_json(force=True)
    topic = (d.get('topic') or '').strip()
    count = max(1, min(20, int(d.get('count') or 5)))
    level = (d.get('level') or 'middle school').strip()

    if not topic:
        return jsonify(error='Enter a topic.'), 400

    endpoint = os.getenv('OLLAMA_URL', 'http://localhost:11434/api/generate')
    model = os.getenv('OLLAMA_MODEL', 'qwen2.5:1.5b')

    schema_example = {
        "questions": [{
            "text": "Question text?",
            "a": "First option",
            "b": "Second option",
            "c": "Third option",
            "d": "Fourth option",
            "correct": "A",
            "explanation": "Why A is correct."
        }]
    }

    base_prompt = (
        f"You are a quiz-question generator for {level} students. "
        f"Create exactly {count} different multiple-choice questions about: {topic}. "
        "Return ONLY one valid JSON object. Do not use Markdown or add commentary. "
        "The object must have a key named questions containing an array. "
        "Every array item MUST contain exactly these keys: text, a, b, c, d, correct, explanation. "
        "The correct field MUST be exactly one uppercase letter: A, B, C, or D. "
        "The a, b, c, and d fields must each contain the full text of one answer option. "
        "Do not put the answer text in the correct field. "
        f"Generate exactly {count} items. Follow this structure: {json.dumps(schema_example)}"
    )

    last_error = "The model did not return valid MCQ questions."
    # Retry once with a corrective prompt if the model returns the wrong JSON shape.
    for attempt in range(2):
        prompt = base_prompt
        if attempt:
            prompt += (
                "\nYour previous response did not match the required structure. "
                "Try again carefully. The correct field must be only A, B, C, or D, "
                "and all four option fields must be non-empty."
            )

        try:
            payload = json.dumps({
                'model': model,
                'prompt': prompt,
                'stream': False,
                'format': 'json',
                'options': {'temperature': 0.2, 'num_predict': 4096}
            }).encode()

            req = urllib.request.Request(
                endpoint, data=payload,
                headers={'Content-Type': 'application/json'},
                method='POST'
            )
            with urllib.request.urlopen(req, timeout=180) as r:
                result = json.loads(r.read().decode('utf-8'))

            raw_content = result.get('response', '')
            parsed = parse_ollama_json(raw_content)
            questions = normalise_ai_questions(parsed)

            # Return only the requested number if the model produced extras.
            questions = questions[:count]
            err = validate_questions(questions) if len(questions) == count else (
                f"Expected {count} questions but the model returned {len(questions)}."
            )

            if not err:
                return jsonify(questions=questions)

            last_error = err

        except Exception as e:
            last_error = str(e)

    return jsonify(
        error=(
            f'Ollama responded, but the quiz could not be formatted correctly: {last_error}. '
            'Try fewer questions or click Generate again.'
        )
    ), 502


init_db()
if __name__=='__main__': app.run(host='0.0.0.0',port=int(os.getenv('PORT','5000')),debug=False)
