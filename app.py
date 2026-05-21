import os
import re
import sqlite3
import shutil
import requests
import pdfplumber
import docx
import html

from pathlib import Path
from datetime import datetime
from fastapi import FastAPI, UploadFile, File, Form
from fastapi.responses import HTMLResponse, RedirectResponse


# =========================================================
# 基础配置
# =========================================================

APP_NAME = "智能招聘自动化系统"
DB_PATH = "recruitment.db"
UPLOAD_DIR = "uploads"

# 飞书机器人 Webhook 地址
# 先不配置也能正常使用，只是不会真正推送飞书
FEISHU_WEBHOOK_URL = "请替换成你的飞书机器人Webhook"

SYSTEM_BASE_URL = "http://127.0.0.1:8000"

Path(UPLOAD_DIR).mkdir(exist_ok=True)

app = FastAPI(title=APP_NAME)


# =========================================================
# 数据库
# =========================================================

def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def init_db():
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS candidates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT,
        gender TEXT,
        phone TEXT,
        email TEXT,
        education TEXT,
        highest_degree TEXT,
        work_years TEXT,
        work_experience TEXT,
        resume_text TEXT,
        resume_file TEXT,
        source TEXT DEFAULT 'BOSS直聘',
        status TEXT DEFAULT '新简历',
        pushed INTEGER DEFAULT 0,
        created_at TEXT,
        updated_at TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS feedbacks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        candidate_id INTEGER,
        stage TEXT,
        interviewer TEXT,
        result TEXT,
        feedback TEXT,
        created_at TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        candidate_id INTEGER,
        action TEXT,
        detail TEXT,
        created_at TEXT
    )
    """)

    conn.commit()
    conn.close()


init_db()


def log_action(candidate_id, action, detail=""):
    conn = get_conn()
    conn.execute(
        "INSERT INTO logs(candidate_id, action, detail, created_at) VALUES (?, ?, ?, ?)",
        (candidate_id, action, detail, now())
    )
    conn.commit()
    conn.close()


def e(value):
    if value is None:
        return ""
    return html.escape(str(value))


def count_where(where="", params=()):
    conn = get_conn()
    sql = "SELECT COUNT(*) FROM candidates"
    if where:
        sql += " WHERE " + where
    total = conn.execute(sql, params).fetchone()[0]
    conn.close()
    return total


# =========================================================
# 简历解析
# =========================================================

def read_pdf(file_path):
    text = ""
    try:
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                text += (page.extract_text() or "") + "\n"
    except Exception as err:
        print("PDF 解析失败：", err)
    return text


def read_docx(file_path):
    text = ""
    try:
        document = docx.Document(file_path)
        for p in document.paragraphs:
            text += p.text + "\n"
    except Exception as err:
        print("Word 解析失败：", err)
    return text


def extract_phone(text):
    match = re.search(r"(1[3-9]\d{9})", text)
    return match.group(1) if match else ""


def extract_email(text):
    match = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
    return match.group(0) if match else ""


def extract_gender(text):
    head = text[:500]
    if re.search(r"性别[:：\s]*男", head) or " 男 " in head:
        return "男"
    if re.search(r"性别[:：\s]*女", head) or " 女 " in head:
        return "女"
    return ""


def extract_highest_degree(text):
    degrees = ["博士", "硕士", "研究生", "本科", "大专", "专科", "高中", "中专"]
    for d in degrees:
        if d in text:
            return d
    return ""


def extract_work_years(text):
    patterns = [
        r"(\d+)\s*年工作经验",
        r"工作经验[:：]?\s*(\d+)\s*年",
        r"(\d+)\s*年经验",
        r"(\d+)\s*年以上",
    ]
    for p in patterns:
        match = re.search(p, text)
        if match:
            return match.group(1) + "年"
    return ""


def extract_name(text):
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    ignore_words = [
        "个人简历", "简历", "求职意向", "工作经历", "教育经历",
        "项目经历", "自我评价", "联系方式", "基本信息", "BOSS直聘"
    ]

    match = re.search(r"姓名[:：]\s*([\u4e00-\u9fa5]{2,4})", text)
    if match:
        return match.group(1)

    for line in lines[:20]:
        if any(w in line for w in ignore_words):
            continue
        if re.fullmatch(r"[\u4e00-\u9fa5]{2,4}", line):
            return line

    return "未识别"


def extract_work_experience(text):
    keywords = ["工作经历", "工作经验", "工作履历", "项目经历", "职业经历"]
    start = -1
    for kw in keywords:
        idx = text.find(kw)
        if idx != -1:
            start = idx
            break

    if start == -1:
        return text[:600].strip()

    return text[start:start + 1200].strip()


def parse_resume(file_path):
    ext = file_path.lower().split(".")[-1]

    if ext == "pdf":
        text = read_pdf(file_path)
    elif ext in ["docx", "doc"]:
        text = read_docx(file_path)
    else:
        text = ""

    degree = extract_highest_degree(text)

    return {
        "name": extract_name(text),
        "gender": extract_gender(text),
        "phone": extract_phone(text),
        "email": extract_email(text),
        "education": degree,
        "highest_degree": degree,
        "work_years": extract_work_years(text),
        "work_experience": extract_work_experience(text),
        "resume_text": text,
    }


# =========================================================
# 飞书推送
# =========================================================

def send_feishu_text(content):
    if not FEISHU_WEBHOOK_URL or FEISHU_WEBHOOK_URL.startswith("请替换"):
        print("\n========== 未配置飞书 Webhook，以下为模拟推送 ==========")
        print(content)
        print("====================================================\n")
        return False

    payload = {
        "msg_type": "text",
        "content": {
            "text": content
        }
    }

    try:
        res = requests.post(FEISHU_WEBHOOK_URL, json=payload, timeout=10)
        print("飞书推送结果：", res.text)
        return res.status_code == 200
    except Exception as err:
        print("飞书推送失败：", err)
        return False


def build_candidate_message(c):
    detail_url = f"{SYSTEM_BASE_URL}/candidate/{c['id']}"
    feedback_url = f"{SYSTEM_BASE_URL}/feedback/{c['id']}"

    return f"""
【新候选人推荐】

姓名：{c['name']}
性别：{c['gender']}
电话：{c['phone']}
邮箱：{c['email']}
最高学历：{c['highest_degree']}
工作年限：{c['work_years']}
来源：{c['source']}
当前状态：{c['status']}

工作经历摘要：
{str(c['work_experience'])[:500]}

查看详情：
{detail_url}

填写反馈：
{feedback_url}
""".strip()


# =========================================================
# 高级版 UI 样式
# =========================================================

BASE_STYLE = """
<style>
* {
    box-sizing: border-box;
}

body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Microsoft YaHei", Arial, sans-serif;
    background: #eef2f6;
    color: #172033;
}

a {
    color: inherit;
}

.app-shell {
    min-height: 100vh;
    display: flex;
}

.sidebar {
    width: 260px;
    background: linear-gradient(180deg, #071826 0%, #0f2638 45%, #111827 100%);
    color: white;
    padding: 26px 20px;
    position: fixed;
    left: 0;
    top: 0;
    bottom: 0;
    box-shadow: 8px 0 30px rgba(15, 23, 42, .18);
}

.logo-row {
    display: flex;
    align-items: center;
    gap: 12px;
    margin-bottom: 28px;
}

.logo-mark {
    width: 42px;
    height: 42px;
    border-radius: 14px;
    background: linear-gradient(135deg, #3b82f6, #22c55e);
    display: flex;
    align-items: center;
    justify-content: center;
    font-weight: 900;
    font-size: 20px;
}

.logo-title {
    font-size: 19px;
    font-weight: 900;
    letter-spacing: .5px;
}

.logo-sub {
    font-size: 11px;
    color: #94a3b8;
    margin-top: 3px;
}

.menu-title {
    font-size: 12px;
    color: #64748b;
    margin: 24px 0 10px;
    padding-left: 10px;
}

.menu a {
    display: flex;
    align-items: center;
    gap: 10px;
    color: #cbd5e1;
    text-decoration: none;
    padding: 12px 14px;
    border-radius: 14px;
    margin-bottom: 8px;
    font-size: 14px;
    transition: .2s;
}

.menu a:hover {
    background: rgba(255,255,255,.09);
    color: white;
    transform: translateX(3px);
}

.sidebar-card {
    margin-top: 26px;
    padding: 16px;
    border-radius: 18px;
    background: rgba(255,255,255,.07);
    border: 1px solid rgba(255,255,255,.08);
}

.sidebar-card-title {
    font-size: 14px;
    font-weight: 800;
    margin-bottom: 8px;
}

.sidebar-card-text {
    font-size: 12px;
    color: #cbd5e1;
    line-height: 1.6;
}

.main {
    margin-left: 260px;
    width: calc(100% - 260px);
}

.topbar {
    height: 76px;
    background: rgba(255,255,255,.9);
    backdrop-filter: blur(14px);
    border-bottom: 1px solid #e2e8f0;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0 34px;
    position: sticky;
    top: 0;
    z-index: 50;
}

.top-title {
    font-size: 22px;
    font-weight: 900;
}

.top-sub {
    font-size: 13px;
    color: #64748b;
    margin-top: 4px;
}

.top-actions {
    display: flex;
    gap: 12px;
    align-items: center;
}

.search-box {
    width: 260px;
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 999px;
    padding: 10px 16px;
    color: #64748b;
    font-size: 13px;
}

.status-pill {
    padding: 9px 13px;
    border-radius: 999px;
    background: #ecfdf5;
    color: #047857;
    font-size: 13px;
    font-weight: 800;
}

.container {
    padding: 30px 34px 50px;
}

.hero {
    background: linear-gradient(135deg, #0f2d3f 0%, #164e63 55%, #0f766e 100%);
    color: white;
    border-radius: 28px;
    padding: 32px;
    margin-bottom: 24px;
    position: relative;
    overflow: hidden;
    box-shadow: 0 20px 45px rgba(15, 23, 42, .18);
}

.hero:after {
    content: "";
    position: absolute;
    width: 380px;
    height: 380px;
    right: -120px;
    top: -160px;
    background: rgba(255,255,255,.08);
    border-radius: 50%;
}

.hero h1 {
    margin: 0 0 12px;
    font-size: 30px;
}

.hero p {
    margin: 0;
    max-width: 760px;
    color: #dbeafe;
    line-height: 1.8;
}

.grid {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 18px;
    margin-bottom: 24px;
}

.stat-card {
    background: white;
    border-radius: 22px;
    padding: 22px;
    border: 1px solid #e5e7eb;
    box-shadow: 0 12px 30px rgba(15, 23, 42, .06);
}

.stat-icon {
    width: 42px;
    height: 42px;
    border-radius: 14px;
    background: #eff6ff;
    color: #2563eb;
    display: flex;
    align-items: center;
    justify-content: center;
    margin-bottom: 14px;
    font-weight: 900;
}

.stat-label {
    color: #64748b;
    font-size: 14px;
}

.stat-number {
    font-size: 34px;
    font-weight: 900;
    margin-top: 6px;
}

.stat-note {
    font-size: 12px;
    color: #94a3b8;
    margin-top: 8px;
}

.panel {
    display: grid;
    grid-template-columns: 1.25fr .75fr;
    gap: 20px;
    margin-bottom: 24px;
}

.card {
    background: white;
    border-radius: 22px;
    padding: 24px;
    margin-bottom: 20px;
    box-shadow: 0 12px 30px rgba(15, 23, 42, .06);
    border: 1px solid #e5e7eb;
}

.card h2 {
    margin: 0 0 18px;
    font-size: 21px;
}

.card h3 {
    margin: 0 0 10px;
}

.btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 10px 16px;
    border-radius: 12px;
    background: #2563eb;
    color: white;
    text-decoration: none;
    border: none;
    cursor: pointer;
    margin-right: 8px;
    margin-bottom: 6px;
    font-size: 14px;
    font-weight: 800;
}

.btn:hover {
    filter: brightness(.96);
}

.btn.gray {
    background: #475569;
}

.btn.green {
    background: #16a34a;
}

.btn.red {
    background: #dc2626;
}

.btn.orange {
    background: #ea580c;
}

.btn.light {
    background: #f1f5f9;
    color: #0f172a;
}

.table-wrap {
    overflow-x: auto;
    border-radius: 18px;
    border: 1px solid #e5e7eb;
}

table {
    width: 100%;
    border-collapse: collapse;
    background: white;
}

th, td {
    border-bottom: 1px solid #e5e7eb;
    padding: 15px 14px;
    text-align: left;
    vertical-align: top;
    font-size: 14px;
}

th {
    background: #f8fafc;
    color: #475569;
    font-weight: 900;
}

tr:hover td {
    background: #f8fafc;
}

input, textarea, select {
    width: 100%;
    padding: 12px 13px;
    border: 1px solid #d1d5db;
    border-radius: 13px;
    box-sizing: border-box;
    margin-bottom: 15px;
    font-size: 14px;
    background: white;
}

label {
    display: block;
    margin-bottom: 7px;
    font-size: 14px;
    font-weight: 900;
    color: #334155;
}

.badge {
    display: inline-block;
    padding: 6px 11px;
    border-radius: 999px;
    background: #eef2ff;
    color: #3730a3;
    font-size: 12px;
    font-weight: 900;
    white-space: nowrap;
}

.badge.green {
    background: #ecfdf5;
    color: #047857;
}

.badge.orange {
    background: #fff7ed;
    color: #c2410c;
}

.badge.red {
    background: #fef2f2;
    color: #b91c1c;
}

.small {
    color: #64748b;
    font-size: 13px;
    line-height: 1.7;
}

.resume-text {
    background: #f8fafc;
    border-radius: 16px;
    padding: 18px;
    border: 1px solid #e2e8f0;
    max-height: 360px;
    overflow: auto;
    white-space: pre-wrap;
    word-break: break-all;
    color: #334155;
    line-height: 1.7;
}

.upload-box {
    border: 2px dashed #cbd5e1;
    background: linear-gradient(180deg, #ffffff 0%, #f8fafc 100%);
    border-radius: 24px;
    padding: 44px;
    text-align: center;
}

.upload-icon {
    width: 70px;
    height: 70px;
    border-radius: 24px;
    background: #eff6ff;
    color: #2563eb;
    font-size: 32px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    margin-bottom: 18px;
}

.funnel {
    display: grid;
    grid-template-columns: repeat(7, 1fr);
    gap: 10px;
}

.funnel-step {
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 16px;
    padding: 14px;
    text-align: center;
}

.funnel-num {
    font-size: 24px;
    font-weight: 900;
    color: #0f766e;
}

.funnel-label {
    font-size: 12px;
    color: #64748b;
    margin-top: 4px;
}

.pipeline-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(240px, 1fr));
    gap: 16px;
    align-items: start;
}

.pipeline-col {
    background: #f8fafc;
    border-radius: 22px;
    padding: 16px;
    border: 1px solid #e2e8f0;
}

.pipeline-title {
    font-weight: 900;
    margin-bottom: 12px;
    display: flex;
    justify-content: space-between;
}

.candidate-mini {
    background: white;
    border-radius: 18px;
    padding: 16px;
    margin-bottom: 12px;
    border: 1px solid #e5e7eb;
    box-shadow: 0 8px 20px rgba(15, 23, 42, .04);
}

.candidate-name {
    font-size: 17px;
    font-weight: 900;
    margin-bottom: 6px;
}

.timeline-item {
    padding: 12px 0;
    border-bottom: 1px solid #e5e7eb;
}

.timeline-item:last-child {
    border-bottom: none;
}

.empty {
    padding: 18px;
    text-align: center;
    color: #94a3b8;
    background: #f8fafc;
    border-radius: 16px;
}

@media (max-width: 1100px) {
    .sidebar {
        position: relative;
        width: 100%;
        height: auto;
    }

    .app-shell {
        display: block;
    }

    .main {
        margin-left: 0;
        width: 100%;
    }

    .grid {
        grid-template-columns: repeat(2, 1fr);
    }

    .panel {
        grid-template-columns: 1fr;
    }

    .pipeline-grid {
        grid-template-columns: 1fr;
    }

    .funnel {
        grid-template-columns: repeat(2, 1fr);
    }
}
</style>
"""


def layout(title, content):
    return f"""
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <title>{e(title)}</title>
    {BASE_STYLE}
</head>
<body>
    <div class="app-shell">
        <aside class="sidebar">
            <div class="logo-row">
                <div class="logo-mark">R</div>
                <div>
                    <div class="logo-title">招聘自动化系统</div>
                    <div class="logo-sub">Recruitment Automation</div>
                </div>
            </div>

            <div class="menu-title">核心功能</div>
            <nav class="menu">
                <a href="/">🏠 工作台首页</a>
                <a href="/upload">📄 简历导入</a>
                <a href="/candidates">👥 候选人库</a>
                <a href="/pipeline">🧭 招聘流程看板</a>
            </nav>

            <div class="menu-title">流程阶段</div>
            <nav class="menu">
                <a href="/candidates">💬 飞书推送</a>
                <a href="/pipeline">🎤 面试反馈</a>
                <a href="/pipeline">📩 Offer 管理</a>
                <a href="/pipeline">🔍 入职背调</a>
            </nav>

            <div class="sidebar-card">
                <div class="sidebar-card-title">系统状态</div>
                <div class="sidebar-card-text">
                    本地 MVP 已运行，可继续升级为飞书交互卡片、多人权限、自动排期与线上部署版本。
                </div>
            </div>
        </aside>

        <main class="main">
            <div class="topbar">
                <div>
                    <div class="top-title">{e(title)}</div>
                    <div class="top-sub">从简历获取到入职背调的全流程自动化管理</div>
                </div>
                <div class="top-actions">
                    <div class="search-box">搜索候选人 / 岗位 / 状态</div>
                    <div class="status-pill">● 本地运行中</div>
                </div>
            </div>

            <div class="container">
                {content}
            </div>
        </main>
    </div>
</body>
</html>
"""


# =========================================================
# 页面：工作台首页
# =========================================================

@app.get("/", response_class=HTMLResponse)
def index():
    total = count_where()
    pushed = count_where("pushed = 1")
    interview = count_where("status LIKE '%面%'")
    offer = count_where("status LIKE '%Offer%'")
    bg = count_where("status LIKE '%背调%'")
    hired = count_where("status = '已入职'")
    new_count = count_where("status = '新简历'")

    conn = get_conn()
    logs = conn.execute("""
        SELECT logs.*, candidates.name
        FROM logs
        LEFT JOIN candidates ON logs.candidate_id = candidates.id
        ORDER BY logs.id DESC
        LIMIT 8
    """).fetchall()
    conn.close()

    log_html = ""
    for l in logs:
        log_html += f"""
        <div class="timeline-item">
            <b>{e(l['action'])}</b>
            <div class="small">{e(l['name'] or '候选人')} · {e(l['detail'])}</div>
            <div class="small">{e(l['created_at'])}</div>
        </div>
        """

    content = f"""
    <div class="hero">
        <h1>智能招聘自动化工作台</h1>
        <p>
            系统用于完成 BOSS 简历导入、简历信息识别、候选人建档、飞书推送、
            面试反馈、Offer 跟进、入职背调的全流程自动化管理。
        </p>
    </div>

    <div class="grid">
        <div class="stat-card">
            <div class="stat-icon">简</div>
            <div class="stat-label">候选人总数</div>
            <div class="stat-number">{total}</div>
            <div class="stat-note">累计进入系统的简历数量</div>
        </div>
        <div class="stat-card">
            <div class="stat-icon">飞</div>
            <div class="stat-label">已推送飞书</div>
            <div class="stat-number">{pushed}</div>
            <div class="stat-note">已发送给 HR / 面试官</div>
        </div>
        <div class="stat-card">
            <div class="stat-icon">面</div>
            <div class="stat-label">面试流程中</div>
            <div class="stat-number">{interview}</div>
            <div class="stat-note">初面 / 二面 / 终面阶段</div>
        </div>
        <div class="stat-card">
            <div class="stat-icon">O</div>
            <div class="stat-label">Offer 阶段</div>
            <div class="stat-number">{offer}</div>
            <div class="stat-note">Offer 待发放或已接受</div>
        </div>
    </div>

    <div class="panel">
        <div class="card">
            <h2>招聘转化漏斗</h2>
            <div class="funnel">
                <div class="funnel-step">
                    <div class="funnel-num">{new_count}</div>
                    <div class="funnel-label">新简历</div>
                </div>
                <div class="funnel-step">
                    <div class="funnel-num">{pushed}</div>
                    <div class="funnel-label">已推送</div>
                </div>
                <div class="funnel-step">
                    <div class="funnel-num">{interview}</div>
                    <div class="funnel-label">面试中</div>
                </div>
                <div class="funnel-step">
                    <div class="funnel-num">{offer}</div>
                    <div class="funnel-label">Offer</div>
                </div>
                <div class="funnel-step">
                    <div class="funnel-num">{bg}</div>
                    <div class="funnel-label">背调</div>
                </div>
                <div class="funnel-step">
                    <div class="funnel-num">{hired}</div>
                    <div class="funnel-label">入职</div>
                </div>
                <div class="funnel-step">
                    <div class="funnel-num">{total}</div>
                    <div class="funnel-label">人才库</div>
                </div>
            </div>
        </div>

        <div class="card">
            <h2>最近操作记录</h2>
            {log_html if log_html else '<div class="empty">暂无操作记录</div>'}
        </div>
    </div>

    <div class="card">
        <h2>快捷操作</h2>
        <a class="btn" href="/upload">上传 BOSS 简历</a>
        <a class="btn green" href="/candidates">查看候选人库</a>
        <a class="btn orange" href="/pipeline">进入流程看板</a>
    </div>
    """
    return layout("工作台首页", content)


# =========================================================
# 页面：上传简历
# =========================================================

@app.get("/upload", response_class=HTMLResponse)
def upload_page():
    content = """
    <div class="card">
        <h2>简历导入中心</h2>
        <p class="small">
            支持上传从 BOSS 直聘下载的 PDF / Word 简历。系统会自动识别姓名、性别、电话、邮箱、学历、工作年限与工作经历。
        </p>

        <div class="upload-box">
            <div class="upload-icon">📄</div>
            <h2>上传候选人简历</h2>
            <p class="small">建议上传 PDF / DOCX 格式，上传后可在详情页人工校正识别结果。</p>

            <form action="/upload" method="post" enctype="multipart/form-data">
                <input type="file" name="file" accept=".pdf,.doc,.docx" required>
                <button class="btn" type="submit">上传并自动识别</button>
                <a class="btn light" href="/candidates">返回候选人库</a>
            </form>
        </div>
    </div>
    """
    return layout("简历导入", content)


@app.post("/upload")
async def upload_resume(file: UploadFile = File(...)):
    filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{file.filename}"
    file_path = os.path.join(UPLOAD_DIR, filename)

    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    data = parse_resume(file_path)

    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
    INSERT INTO candidates (
        name, gender, phone, email, education, highest_degree,
        work_years, work_experience, resume_text, resume_file,
        source, status, pushed, created_at, updated_at
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        data["name"], data["gender"], data["phone"], data["email"],
        data["education"], data["highest_degree"], data["work_years"],
        data["work_experience"], data["resume_text"], file_path,
        "BOSS直聘", "新简历", 0, now(), now()
    ))

    candidate_id = cur.lastrowid
    conn.commit()
    conn.close()

    log_action(candidate_id, "上传简历", f"上传文件：{filename}")

    return RedirectResponse(url=f"/candidate/{candidate_id}", status_code=303)


# =========================================================
# 页面：候选人库
# =========================================================

@app.get("/candidates", response_class=HTMLResponse)
def candidate_list():
    conn = get_conn()
    candidates = conn.execute("SELECT * FROM candidates ORDER BY id DESC").fetchall()
    conn.close()

    rows = ""
    for c in candidates:
        pushed_text = "<span class='badge green'>已推送</span>" if c["pushed"] else "<span class='badge orange'>未推送</span>"
        rows += f"""
        <tr>
            <td><b>#{c['id']}</b></td>
            <td>
                <b>{e(c['name'])}</b>
                <div class="small">{e(c['source'])}</div>
            </td>
            <td>{e(c['phone'])}</td>
            <td>{e(c['email'])}</td>
            <td>{e(c['highest_degree'])}</td>
            <td>{e(c['work_years'])}</td>
            <td><span class="badge">{e(c['status'])}</span></td>
            <td>{pushed_text}</td>
            <td>
                <a class="btn gray" href="/candidate/{c['id']}">详情</a>
                <a class="btn green" href="/push/{c['id']}">推送</a>
                <a class="btn orange" href="/feedback/{c['id']}">反馈</a>
            </td>
        </tr>
        """

    content = f"""
    <div class="card">
        <h2>候选人库</h2>
        <p class="small">集中管理所有从 BOSS 导入的候选人，支持查看详情、飞书推送和面试反馈。</p>
        <a class="btn" href="/upload">新增简历</a>
        <br><br>

        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>ID</th>
                        <th>候选人</th>
                        <th>电话</th>
                        <th>邮箱</th>
                        <th>学历</th>
                        <th>经验</th>
                        <th>状态</th>
                        <th>飞书</th>
                        <th>操作</th>
                    </tr>
                </thead>
                <tbody>
                    {rows if rows else '<tr><td colspan="9"><div class="empty">暂无候选人，请先上传简历</div></td></tr>'}
                </tbody>
            </table>
        </div>
    </div>
    """

    return layout("候选人库", content)


# =========================================================
# 页面：候选人详情
# =========================================================

@app.get("/candidate/{candidate_id}", response_class=HTMLResponse)
def candidate_detail(candidate_id: int):
    conn = get_conn()
    c = conn.execute("SELECT * FROM candidates WHERE id = ?", (candidate_id,)).fetchone()
    feedbacks = conn.execute("SELECT * FROM feedbacks WHERE candidate_id = ? ORDER BY id DESC", (candidate_id,)).fetchall()
    logs = conn.execute("SELECT * FROM logs WHERE candidate_id = ? ORDER BY id DESC", (candidate_id,)).fetchall()
    conn.close()

    if not c:
        return layout("未找到候选人", "<div class='card'>候选人不存在</div>")

    feedback_html = ""
    for f in feedbacks:
        badge_class = "green" if f["result"] in ["通过", "建议录用", "背调通过"] else "red" if "不通过" in f["result"] else "orange"
        feedback_html += f"""
        <div class="timeline-item">
            <b>{e(f['stage'])}</b> <span class="badge {badge_class}">{e(f['result'])}</span>
            <div class="small">反馈人：{e(f['interviewer'])}</div>
            <div>{e(f['feedback'])}</div>
            <div class="small">{e(f['created_at'])}</div>
        </div>
        """

    log_html = ""
    for l in logs:
        log_html += f"""
        <div class="timeline-item">
            <b>{e(l['action'])}</b>
            <div class="small">{e(l['detail'])}</div>
            <div class="small">{e(l['created_at'])}</div>
        </div>
        """

    content = f"""
    <div class="grid">
        <div class="stat-card">
            <div class="stat-icon">人</div>
            <div class="stat-label">候选人</div>
            <div class="stat-number" style="font-size:28px;">{e(c['name'])}</div>
            <div class="stat-note">{e(c['gender']) or '性别未识别'}</div>
        </div>
        <div class="stat-card">
            <div class="stat-icon">学</div>
            <div class="stat-label">最高学历</div>
            <div class="stat-number" style="font-size:28px;">{e(c['highest_degree']) or '-'}</div>
            <div class="stat-note">系统自动识别，可人工修改</div>
        </div>
        <div class="stat-card">
            <div class="stat-icon">经</div>
            <div class="stat-label">工作年限</div>
            <div class="stat-number" style="font-size:28px;">{e(c['work_years']) or '-'}</div>
            <div class="stat-note">来自简历文本识别</div>
        </div>
        <div class="stat-card">
            <div class="stat-icon">状</div>
            <div class="stat-label">当前状态</div>
            <div class="stat-number" style="font-size:24px;">{e(c['status'])}</div>
            <div class="stat-note">招聘流程实时状态</div>
        </div>
    </div>

    <div class="panel">
        <div class="card">
            <h2>候选人档案</h2>
            <form action="/candidate/{candidate_id}/update" method="post">
                <label>姓名</label>
                <input name="name" value="{e(c['name'])}">

                <label>性别</label>
                <input name="gender" value="{e(c['gender'])}">

                <label>电话</label>
                <input name="phone" value="{e(c['phone'])}">

                <label>邮箱</label>
                <input name="email" value="{e(c['email'])}">

                <label>最高学历</label>
                <input name="highest_degree" value="{e(c['highest_degree'])}">

                <label>工作年限</label>
                <input name="work_years" value="{e(c['work_years'])}">

                <label>工作经历</label>
                <textarea name="work_experience" rows="8">{e(c['work_experience'])}</textarea>

                <label>当前状态</label>
                <select name="status">
                    {status_options(c['status'])}
                </select>

                <button class="btn" type="submit">保存修改</button>
                <a class="btn green" href="/push/{candidate_id}">推送飞书</a>
                <a class="btn orange" href="/feedback/{candidate_id}">填写反馈</a>
                <a class="btn light" href="/candidates">返回列表</a>
            </form>
        </div>

        <div>
            <div class="card">
                <h2>面试反馈</h2>
                {feedback_html if feedback_html else '<div class="empty">暂无面试反馈</div>'}
            </div>

            <div class="card">
                <h2>操作日志</h2>
                {log_html if log_html else '<div class="empty">暂无操作日志</div>'}
            </div>
        </div>
    </div>

    <div class="card">
        <h2>简历原文预览</h2>
        <div class="resume-text">{e(c['resume_text'])[:5000] if c['resume_text'] else '暂无简历原文'}</div>
    </div>
    """

    return layout("候选人详情", content)


def status_options(current):
    statuses = [
        "新简历", "已推送", "初面待安排", "初面通过", "初面不通过",
        "二面待安排", "二面通过", "二面不通过",
        "Offer待发放", "Offer已接受", "背调中", "背调通过",
        "背调不通过", "已入职", "加入人才库"
    ]

    html_options = ""
    for s in statuses:
        selected = "selected" if s == current else ""
        html_options += f'<option {selected}>{e(s)}</option>'
    return html_options


@app.post("/candidate/{candidate_id}/update")
def update_candidate(
    candidate_id: int,
    name: str = Form(""),
    gender: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    highest_degree: str = Form(""),
    work_years: str = Form(""),
    work_experience: str = Form(""),
    status: str = Form("")
):
    conn = get_conn()
    conn.execute("""
    UPDATE candidates SET
        name = ?,
        gender = ?,
        phone = ?,
        email = ?,
        highest_degree = ?,
        work_years = ?,
        work_experience = ?,
        status = ?,
        updated_at = ?
    WHERE id = ?
    """, (
        name, gender, phone, email, highest_degree,
        work_years, work_experience, status, now(), candidate_id
    ))
    conn.commit()
    conn.close()

    log_action(candidate_id, "修改候选人信息", f"状态更新为：{status}")
    return RedirectResponse(url=f"/candidate/{candidate_id}", status_code=303)


# =========================================================
# 飞书推送
# =========================================================

@app.get("/push/{candidate_id}")
def push_candidate(candidate_id: int):
    conn = get_conn()
    c = conn.execute("SELECT * FROM candidates WHERE id = ?", (candidate_id,)).fetchone()

    if not c:
        conn.close()
        return RedirectResponse(url="/candidates", status_code=303)

    message = build_candidate_message(c)
    send_feishu_text(message)

    conn.execute("""
    UPDATE candidates SET pushed = 1, status = ?, updated_at = ?
    WHERE id = ?
    """, ("已推送", now(), candidate_id))

    conn.commit()
    conn.close()

    log_action(candidate_id, "推送飞书", "候选人信息已推送到飞书")
    return RedirectResponse(url=f"/candidate/{candidate_id}", status_code=303)


# =========================================================
# 面试反馈
# =========================================================

@app.get("/feedback/{candidate_id}", response_class=HTMLResponse)
def feedback_page(candidate_id: int):
    conn = get_conn()
    c = conn.execute("SELECT * FROM candidates WHERE id = ?", (candidate_id,)).fetchone()
    conn.close()

    if not c:
        return layout("未找到候选人", "<div class='card'>候选人不存在</div>")

    content = f"""
    <div class="card">
        <h2>面试反馈中心</h2>
        <p class="small">候选人：<b>{e(c['name'])}</b> ｜ 当前状态：<span class="badge">{e(c['status'])}</span></p>

        <form action="/feedback/{candidate_id}" method="post">
            <label>面试阶段</label>
            <select name="stage">
                <option>初面</option>
                <option>二面</option>
                <option>终面</option>
                <option>Offer沟通</option>
                <option>背调</option>
            </select>

            <label>面试官 / 反馈人</label>
            <input name="interviewer" placeholder="例如：技术负责人 / HR / 部门负责人">

            <label>反馈结果</label>
            <select name="result">
                <option>通过</option>
                <option>不通过</option>
                <option>待复试</option>
                <option>建议录用</option>
                <option>暂缓</option>
                <option>背调通过</option>
                <option>背调不通过</option>
            </select>

            <label>反馈内容</label>
            <textarea name="feedback" rows="10" placeholder="请输入专业能力、沟通能力、薪资匹配、到岗时间、综合评价等"></textarea>

            <button class="btn" type="submit">提交反馈</button>
            <a class="btn light" href="/candidate/{candidate_id}">返回候选人详情</a>
        </form>
    </div>
    """
    return layout("面试反馈", content)


@app.post("/feedback/{candidate_id}")
def save_feedback(
    candidate_id: int,
    stage: str = Form(...),
    interviewer: str = Form(""),
    result: str = Form(...),
    feedback: str = Form("")
):
    if stage == "初面" and result == "通过":
        status = "二面待安排"
    elif stage == "初面" and result == "不通过":
        status = "初面不通过"
    elif stage == "二面" and result in ["通过", "建议录用"]:
        status = "Offer待发放"
    elif stage == "二面" and result == "不通过":
        status = "二面不通过"
    elif stage == "终面" and result in ["通过", "建议录用"]:
        status = "Offer待发放"
    elif stage == "Offer沟通" and result == "通过":
        status = "Offer已接受"
    elif stage == "背调" and result == "背调通过":
        status = "背调通过"
    elif stage == "背调" and result == "背调不通过":
        status = "背调不通过"
    else:
        status = f"{stage}-{result}"

    conn = get_conn()
    conn.execute("""
    INSERT INTO feedbacks(candidate_id, stage, interviewer, result, feedback, created_at)
    VALUES (?, ?, ?, ?, ?, ?)
    """, (candidate_id, stage, interviewer, result, feedback, now()))

    conn.execute("""
    UPDATE candidates SET status = ?, updated_at = ?
    WHERE id = ?
    """, (status, now(), candidate_id))

    conn.commit()
    conn.close()

    log_action(candidate_id, "提交面试反馈", f"{stage}：{result}")

    message = f"""
【招聘流程反馈】

候选人ID：{candidate_id}
面试阶段：{stage}
反馈人：{interviewer}
结果：{result}
状态更新：{status}

反馈内容：
{feedback}
""".strip()

    send_feishu_text(message)

    return RedirectResponse(url=f"/candidate/{candidate_id}", status_code=303)


# =========================================================
# 流程看板
# =========================================================

@app.get("/pipeline", response_class=HTMLResponse)
def pipeline():
    stages = [
        "新简历", "已推送", "初面待安排", "二面待安排",
        "Offer待发放", "Offer已接受", "背调中", "背调通过",
        "已入职", "加入人才库"
    ]

    conn = get_conn()
    html_cols = ""

    for s in stages:
        candidates = conn.execute(
            "SELECT * FROM candidates WHERE status = ? ORDER BY id DESC",
            (s,)
        ).fetchall()

        items = ""
        for c in candidates:
            items += f"""
            <div class="candidate-mini">
                <div class="candidate-name">{e(c['name'])}</div>
                <div class="small">{e(c['phone'])}</div>
                <div class="small">{e(c['highest_degree']) or '-'} / {e(c['work_years']) or '-'}</div>
                <br>
                <a class="btn gray" href="/candidate/{c['id']}">查看</a>
                <a class="btn orange" href="/feedback/{c['id']}">反馈</a>
            </div>
            """

        html_cols += f"""
        <div class="pipeline-col">
            <div class="pipeline-title">
                <span>{e(s)}</span>
                <span class="badge">{len(candidates)}</span>
            </div>
            {items if items else '<div class="empty">暂无候选人</div>'}
        </div>
        """

    conn.close()

    content = f"""
    <div class="card">
        <h2>招聘流程看板</h2>
        <p class="small">按照候选人当前状态自动分组，方便查看从简历导入到入职背调的全流程进展。</p>
    </div>

    <div class="pipeline-grid">
        {html_cols}
    </div>
    """

    return layout("招聘流程看板", content)


# =========================================================
# 启动命令
# python -m uvicorn app:app --reload --host 127.0.0.1 --port 8000
# =========================================================