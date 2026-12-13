import os
import asyncio
import logging
import json
from datetime import datetime, timedelta
from functools import wraps

from flask import Flask, render_template, request, redirect, url_for, flash, jsonify
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from flask_sqlalchemy import SQLAlchemy
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

# تحميل المتغيرات البيئية
load_dotenv()

# --- إعدادات التطبيق ---
app = Flask(__name__)
app.config['SECRET_KEY'] = 'your-secret-key-change-me' # يفضل تغييرها
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///exam.db'
app.config['GOOGLE_CLIENT_ID'] = os.getenv('GOOGLE_CLIENT_ID')
app.config['GOOGLE_CLIENT_SECRET'] = os.getenv('GOOGLE_CLIENT_SECRET')
app.config['GEMINI_API_KEY'] = os.getenv('GEMINI_API_KEY')
app.config['EXAM_URL'] = os.getenv('EXAM_URL', 'https://example-tofas-mock.edu/login')

db = SQLAlchemy(app)
login_manager = LoginManager()
login_manager.init_app(app)

# إدارة الجلسات النشطة
active_sessions = set()

# --- نماذج قاعدة البيانات ---
class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    google_id = db.Column(db.String(50), unique=True, nullable=True)
    phone = db.Column(db.String(20), unique=True, nullable=True)
    email = db.Column(db.String(100))
    username = db.Column(db.String(50))
    is_admin = db.Column(db.Boolean, default=False)
    subscription_type = db.Column(db.String(20), default='free') # free, premium
    questions_solved = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def get_id(self):
        return str(self.id)

class SessionLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    student_code = db.Column(db.String(50))
    status = db.Column(db.String(20))
    started_at = db.Column(db.DateTime)
    solved_count = db.Column(db.Integer, default=0)
    details = db.Column(db.Text)

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# --- أدوات مساعدة ---
def parse_user_ids(raw_value: str) -> set[int]:
    ids = set()
    for part in raw_value.split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids

ADMIN_PHONE = "01043503850"

def check_subscription(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated:
            return redirect(url_for('login'))
        
        if current_user.subscription_type == 'premium':
            return func(*args, **kwargs)
        
        # منطق المجاني: مثلاً 3 أسئلة كحد أقصى في اليوم
        today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        yesterday_end = today_start - timedelta(days=1)
        
        count = SessionLog.query.filter(
            SessionLog.user_id == current_user.id,
            SessionLog.started_at >= yesterday_end
        ).count()
        
        if count >= 3:
            flash("لقد استهلكت عدد الأسئلة المجانية لك اليوم. اشترك في البريميوم للمزيد!", "warning")
            return redirect(url_for('dashboard'))
            
        return func(*args, **kwargs)
    return wrapper

# --- واجهات الويب ---
@app.route('/')
def index():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    return render_template('index.html', show_nav=False)

@app.route('/login/google')
def google_login():
    # هنا يتم توجيه المستخدم لصفحة جوجل (يتطلب إعداد Google OAuth)
    # للتبسيط سأفترض أن جوجل يعيدنا مع المعرف
    # في تطبيق حقيقي نستخدم flask_dance أو flask-login مع provider
    # هنا محاكاة سريعة:
    user = User.query.filter_by(google_id="google_123").first()
    if not user:
        user = User(google_id="google_123", email="user@gmail.com", username="Google User")
        db.session.add(user)
        db.session.commit()
    login_user(user)
    return redirect(url_for('dashboard'))

@app.route('/login/phone', methods=['POST'])
def login_phone():
    phone = request.form.get('phone')
    user = User.query.filter_by(phone=phone).first()
    if not user:
        user = User(phone=phone, username=f"User_{phone}", subscription_type='free')
        db.session.add(user)
        db.session.commit()
    login_user(user)
    return redirect(url_for('dashboard'))

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('index'))

@app.route('/dashboard')
@login_required
def dashboard():
    # التحقق من أن المدير هو الرقم المحدد
    if current_user.phone == ADMIN_PHONE or current_user.is_admin:
        is_admin = True
    else:
        is_admin = False
    
    stats = {
        'total_users': User.query.count(),
        'premium_users': User.query.filter_by(subscription_type='premium').count(),
        'total_sessions': SessionLog.query.count()
    }
    
    return render_template('dashboard.html', user=current_user, is_admin=is_admin, stats=stats)

@app.route('/solve', methods=['POST'])
@check_subscription
def solve_exam():
    data = request.json
    student_code = data.get('student_code')
    
    if not student_code:
        return jsonify({'error': 'أدخل كود الطالب'}), 400

    # إنشاء سجل الجلسة
    session_log = SessionLog(
        user_id=current_user.id,
        student_code=student_code,
        status='running',
        started_at=datetime.utcnow()
    )
    db.session.add(session_log)
    db.session.commit()

    try:
        result = run_exam_session_sync(student_code, current_user.id, session_log.id)
        
        # تحديث حالة المستخدم
        current_user.questions_solved += result['total_solved']
        
        # إذا كان مجانيًا، نحدده كمستخدم مدفوع بعد تجربة معينة أو نتركه (هنا نتركه مجانيًا ولكن نعد الأسئلة)
        
        session_log.status = 'completed'
        session_log.solved_count = result['total_solved']
        session_log.details = json.dumps(result['log'])
        db.session.commit()

        return jsonify({
            'status': 'success',
            'data': result
        })

    except Exception as e:
        session_log.status = 'failed'
        session_log.details = str(e)
        db.session.commit()
        return jsonify({'error': str(e)}), 500

def run_exam_session_sync(student_code, user_id, session_id):
    client = genai.Client(api_key=app.config['AQ.Ab8RN6IajTH3Ww3yLcrSqVrde9DS7ese57kyIb8bXorqulVPUg'])
    
    # ملاحظة: سنقوم بتغيير مسار المتصفح ليكون Headless بشكل آمن
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        
        try:
            page.goto(app.config['EXAM_URL'], wait_until="networkidle", timeout=30000)
            
            # تعديل حقول الدخول
            # تأكد من أن هذه الـ Selectors تتطابق مع موقع الامتحان الفعلي
            page.fill('input[name="student_code"]', student_code)
            page.click('button[type="submit"]')
            page.wait_for_selector(".question-container", timeout=20000)

            log = []
            q_num = 1
            
            while True:
                q_container = page.locator(".question-container").first
                question_text = page.inner_text(".question-text").strip()
                
                option_elements = page.locator(".option-item")
                opt_count = option_elements.count()
                if opt_count == 0: break

                options = [option_elements.nth(i).inner_text().strip() for i in range(opt_count)]
                image_bytes = q_container.screenshot(type="png")

                # استدعاء الذكاء الاصطناعي
                formatted_options = "\n".join(f"{i}: {opt}" for i, opt in enumerate(options))
                prompt = f"""أنت خبير في حل أسئلة التفكير المنطقي والتحليلي والأنماط (مثل امتحان توفاس التجريبي).
حلّل السؤال والاختيارات والصورة المرفقة (إن وُجدت) بعناية واختر رقم الخيار الصحيح.

نص السؤال:
{question_text}

الاختيارات:
{formatted_options}
"""
                contents = []
                if image_bytes:
                    contents.append(types.Part.from_bytes(data=image_bytes, mime_type="image/png"))
                contents.append(prompt)

                response = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=contents,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=ExamAnswer,
                        temperature=0.1,
                    ),
                )

                result = response.parsed
                if result is None: raise ValueError("لم يرجع النموذج إجابة منظمة صالحة.")

                safe_idx = max(0, min(result.chosen_index, len(options) - 1))
                option_elements.nth(safe_idx).click()
                
                log.append({"number": q_num, "answer": options[safe_idx], "reasoning": result.reasoning})

                next_btn = page.locator("button.next-question")
                if next_btn.is_visible() and next_btn.is_enabled():
                    next_btn.click()
                    page.wait_for_timeout(800)
                    q_num += 1
                else:
                    submit_btn = page.locator("button.submit-exam")
                    if submit_btn.is_visible() and submit_btn.is_enabled():
                        submit_btn.click()
                    break
                    
            return {'total_solved': len(log), 'log': log}

        finally:
            browser.close()

class ExamAnswer(BaseModel):
    chosen_index: int = Field(description="فهرس الاختيار الصحيح بدءا من 0")
    reasoning: str = Field(description="شرح مختصر")

if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        # جعل أول مستخدم مسجل هو الأدمن تلقائيًا لتسهيل التجربة
        first_user = User.query.first()
        if first_user:
            first_user.is_admin = True
            db.session.commit()
    app.run(debug=True)