# -*- coding: utf-8 -*-
"""
校园活动管理系统 —— 后端（单文件 app.py）
带登录、角色权限、分类筛选、名额限制、验证码报名

安装与运行：
    pip install flask flask-cors flask-sqlalchemy
    python app.py

测试账号（首次运行自动创建）：
    管理员  admin / 123456
    学生    stu1  / 123456   张三   13800000001
            stu2  / 123456   李四   13800000002
            stu3  / 123456   王五   13800000003
            stu4  / 123456   赵六   13800000004

接口一览：
    POST   /api/login                              登录 → 返回 token 和 role
    POST   /api/logout                             退出登录
    POST   /api/send_code                          模拟发送验证码（控制台打印 + 直接返回）
    GET    /api/activities                         活动列表（公开，多条件筛选）
    POST   /api/activities                         新增活动（仅 admin）
    PUT    /api/activities/<id>                    修改活动（仅 admin）
    DELETE /api/activities/<id>                    删除活动（仅 admin）
    POST   /api/activities/<id>/register           报名（phone + code，验证码校验）
    DELETE /api/activities/<id>/register           取消报名（按姓名）
    GET    /api/activities/<id>/registrations      查看报名名单（仅 admin）

活动分类只能取这 7 个值：
    技能特长、思想成长、实践实习、创新创业、志愿公益、文体活动、工作履历

鉴权方式：
    登录拿到 token 后，需要权限的请求要带请求头： Authorization: Bearer <token>
"""

import os
import random
import secrets
import sqlite3
import time
from functools import wraps

from flask import Flask, g, jsonify, request
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy

# ===========================================================================
# 一、常量与配置
# ===========================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "activity.db").replace("\\", "/")

# 活动分类：严格按规范来，新增/修改时只接受这几个值
CATEGORIES = [
    "技能特长",
    "思想成长",
    "实践实习",
    "创新创业",
    "志愿公益",
    "文体活动",
    "工作履历",
]

# 上一版用过的旧分类，启动时自动映射到新分类
LEGACY_CATEGORY_MAP = {
    "文艺类": "文体活动",
    "公益类": "志愿公益",
    "学院活动": "思想成长",
    "其他": "文体活动",
}

# 验证码存在内存里：{手机号: {"code": "123456", "expires": 过期时间戳}}
# 重启服务会清空，重新发一次即可
CODES = {}
CODE_TTL = 300          # 验证码有效期（秒）

app = Flask(__name__)

# 开启跨域：允许所有来源，自动放行 Authorization 头
CORS(app)

app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + DB_PATH
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# 返回 JSON 时不转义中文
try:
    app.json.ensure_ascii = False          # Flask 2.3+
except AttributeError:
    app.config["JSON_AS_ASCII"] = False    # 老版本 Flask

db = SQLAlchemy(app)

# 简易 token 存储：token → {id, username, role}
TOKENS = {}


# ===========================================================================
# 二、数据模型
# ===========================================================================
class User(db.Model):
    """用户表：id / username / password / role / name / phone"""

    __tablename__ = "user"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    username = db.Column(db.String(50), unique=True, nullable=False, index=True)
    password = db.Column(db.String(100), nullable=False)   # 教学项目存明文；生产请存哈希
    role = db.Column(db.String(20), nullable=False, default="student")
    name = db.Column(db.String(50), nullable=False, default="")     # 真实姓名（学生）
    phone = db.Column(db.String(30), nullable=False, default="", index=True)

    def to_dict(self):
        return {
            "id": self.id,
            "username": self.username,
            "role": self.role,
            "name": self.name,
            "phone": self.phone,
        }


class Activity(db.Model):
    """活动表：id / title / category / start_date / end_date / location / max_quota / description"""

    __tablename__ = "activity"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    title = db.Column(db.String(100), nullable=False)
    category = db.Column(db.String(30), nullable=False, default="文体活动")
    start_date = db.Column(db.String(30), nullable=False, default="")   # "2026-12-05"
    end_date = db.Column(db.String(30), nullable=False, default="")     # "2026-12-06"
    location = db.Column(db.String(100), nullable=False, default="")
    max_quota = db.Column(db.Integer, nullable=False, default=50)
    description = db.Column(db.Text, default="")

    # 老版本的 time 列（数据库里已存在且 NOT NULL），保留以兼容老数据
    time = db.Column(db.String(50), nullable=False, default="")

    registrations = db.relationship(
        "Registration", backref="activity", cascade="all, delete-orphan", lazy="select"
    )

    def to_dict(self, current_count=None):
        if current_count is None:
            current_count = len(self.registrations)

        quota = self.max_quota if self.max_quota is not None else 50
        return {
            "id": self.id,
            "title": self.title,
            "category": self.category or "文体活动",
            "start_date": self.start_date or "",
            "end_date": self.end_date or "",
            "location": self.location,
            "max_quota": quota,
            "description": self.description,
            "time": self.time or "",
            "current_count": current_count,
            "registered_count": current_count,
            "remaining": max(0, quota - current_count),
            "is_full": current_count >= quota,
        }


class Registration(db.Model):
    """报名表：id / activity_id / username / name / phone"""

    __tablename__ = "registration"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    activity_id = db.Column(
        db.Integer, db.ForeignKey("activity.id"), nullable=False, index=True
    )
    username = db.Column(db.String(50), nullable=False, default="", index=True)  # 报名账号
    name = db.Column(db.String(50), nullable=False, index=True)                  # 真实姓名
    phone = db.Column(db.String(30), nullable=False)

    def to_dict(self):
        return {
            "id": self.id,
            "activity_id": self.activity_id,
            "username": self.username or "",
            "name": self.name,
            "phone": self.phone,
        }


# ===========================================================================
# 三、建表 / 老库自动升级 / 初始化账号
# ===========================================================================
def table_columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def add_column(conn, table, column, ddl, changed):
    """缺列才加，加完记录下来。"""
    if column not in table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
        changed.append(f"{table}.{column}")


def ensure_schema():
    """
    create_all 只会建新表，不会给旧表加列，所以这里手动补：
      · user         补 name / phone
      · activity     补 start_date / end_date / max_quota / category
      · registration 补 username
    已经有的列会跳过，可以每次启动都跑。
    """
    conn = sqlite3.connect(DB_PATH)
    changed = []
    migrated = 0
    try:
        if table_columns(conn, "user"):
            add_column(conn, "user", "name",
                       "name VARCHAR(50) NOT NULL DEFAULT ''", changed)
            add_column(conn, "user", "phone",
                       "phone VARCHAR(30) NOT NULL DEFAULT ''", changed)

        if table_columns(conn, "activity"):
            add_column(conn, "activity", "start_date",
                       "start_date VARCHAR(30) NOT NULL DEFAULT ''", changed)
            add_column(conn, "activity", "end_date",
                       "end_date VARCHAR(30) NOT NULL DEFAULT ''", changed)
            add_column(conn, "activity", "max_quota",
                       "max_quota INTEGER NOT NULL DEFAULT 50", changed)
            add_column(conn, "activity", "category",
                       "category VARCHAR(30) NOT NULL DEFAULT '文体活动'", changed)

        if table_columns(conn, "registration"):
            add_column(conn, "registration", "username",
                       "username VARCHAR(50) NOT NULL DEFAULT ''", changed)

        # 旧分类 → 新分类（只影响恰好等于旧值的行，跑多少次都安全）
        if "category" in table_columns(conn, "activity"):
            for old, new in LEGACY_CATEGORY_MAP.items():
                cursor = conn.execute(
                    "UPDATE activity SET category = ? WHERE category = ?", (new, old)
                )
                migrated += cursor.rowcount or 0

        conn.commit()
    finally:
        conn.close()

    if changed:
        print("[初始化] 老数据库已自动升级，新增列：" + "、".join(changed))
    if migrated:
        print(f"[初始化] 已把 {migrated} 条活动的旧分类转换成新分类")


def seed_users():
    """
    启动时补齐测试账号：库里没有的才创建，不会覆盖已存在的密码。
    (账号, 密码, 角色, 姓名, 手机号)
    """
    presets = [
        ("admin", "123456", "admin", "管理员", ""),
        ("stu1", "123456", "student", "张三", "13800000001"),
        ("stu2", "123456", "student", "李四", "13800000002"),
        ("stu3", "123456", "student", "王五", "13800000003"),
        ("stu4", "123456", "student", "赵六", "13800000004"),
    ]
    created = []
    for username, password, role, name, phone in presets:
        if User.query.filter_by(username=username).first() is None:
            db.session.add(User(
                username=username, password=password, role=role,
                name=name, phone=phone,
            ))
            created.append(f"{username}（{name}）/ {password}")
    if created:
        db.session.commit()
        print("[初始化] 已创建测试账号：" + "、".join(created))


# ===========================================================================
# 四、登录状态与权限装饰器
# ===========================================================================
def read_token():
    """从请求头取 token，支持 'Bearer xxx' 和直接传 'xxx'。"""
    header = (request.headers.get("Authorization") or "").strip()
    if header.lower().startswith("bearer "):
        header = header[7:].strip()
    return header


@app.before_request
def load_current_user():
    g.user = None
    token = read_token()
    if token:
        g.user = TOKENS.get(token)


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if g.user is None:
            return jsonify({"error": "请先登录"}), 401
        return view(*args, **kwargs)
    return wrapper


def admin_required(view):
    """必须是 admin；学生访问返回 403 {"error": "无权限"}。"""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if g.user is None:
            return jsonify({"error": "请先登录"}), 401
        if g.user.get("role") != "admin":
            return jsonify({"error": "无权限"}), 403
        return view(*args, **kwargs)
    return wrapper


# ===========================================================================
# 五、小工具
# ===========================================================================
def body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def text(data, key, max_len=None):
    value = str(data.get(key) or "").strip()
    return value[:max_len] if max_len else value


def check_category(value):
    """校验分类。返回 (分类, 错误信息)。"""
    if not value:
        return "文体活动", None
    if value not in CATEGORIES:
        return None, "活动分类只能是：" + "、".join(CATEGORIES)
    return value, None


def parse_quota(data, default=50):
    raw = data.get("max_quota")
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return default, None
    try:
        quota = int(raw)
    except (TypeError, ValueError):
        return None, "名额上限 max_quota 必须是整数"
    if quota <= 0:
        return None, "名额上限 max_quota 必须大于 0"
    return quota, None


def activity_counts():
    rows = (
        db.session.query(Registration.activity_id, db.func.count(Registration.id))
        .group_by(Registration.activity_id)
        .all()
    )
    return {activity_id: count for activity_id, count in rows}


def verify_code(phone, code):
    """
    校验验证码。返回 (是否通过, 错误信息, HTTP 状态码)。
    校验通过后不删除，等报名成功再删（这样填错姓名之类的还能重试）。
    """
    record = CODES.get(phone)
    if record is None:
        return False, "请先获取验证码", 400
    if record["expires"] < time.time():
        CODES.pop(phone, None)
        return False, "验证码已过期，请重新获取", 400
    if record["code"] != code:
        return False, "验证码错误", 400
    return True, None, 200


# ===========================================================================
# 六、登录 / 退出 / 验证码
# ===========================================================================
@app.route("/api/login", methods=["POST"])
def login():
    """登录：{"username": "stu1", "password": "123456"} → {"token": "...", "role": "student"}"""
    data = body()
    username = text(data, "username")
    password = str(data.get("password") or "")

    if not username or not password:
        return jsonify({"error": "请输入账号和密码"}), 400

    user = User.query.filter_by(username=username).first()
    if user is None or user.password != password:
        return jsonify({"error": "账号或密码错误"}), 401

    token = secrets.token_urlsafe(24)
    TOKENS[token] = {"id": user.id, "username": user.username, "role": user.role}

    return jsonify({
        "token": token,
        "role": user.role,
        "username": user.username,
        "name": user.name or "",
        "phone": user.phone or "",
        "user_id": user.id,
        "message": "登录成功",
    })


@app.route("/api/logout", methods=["POST"])
@login_required
def logout():
    TOKENS.pop(read_token(), None)
    return jsonify({"message": "已退出登录"})


@app.route("/api/send_code", methods=["POST"])
def send_code():
    """
    模拟发送短信验证码：{"phone": "13800000001"}
    → 控制台打印验证码，同时直接返回给前端（方便测试）
    """
    data = body()
    phone = text(data, "phone", 30)

    if not phone:
        return jsonify({"error": "请提供手机号 phone"}), 400
    if not phone.isdigit() or not 6 <= len(phone) <= 20:
        return jsonify({"error": "手机号格式不正确（应为 6~20 位数字）"}), 400

    code = f"{random.randint(0, 999999):06d}"
    CODES[phone] = {"code": code, "expires": time.time() + CODE_TTL}

    print(f"[模拟短信] 手机号 {phone} 的验证码是 {code}（{CODE_TTL // 60} 分钟内有效）")

    return jsonify({
        "message": "验证码已发送",
        "code": code,                 # 真实项目不要返回，这里只为方便联调
        "phone": phone,
        "expires_in": CODE_TTL,
    })


# ===========================================================================
# 七、活动接口
# ===========================================================================
@app.route("/api/activities", methods=["GET"])
def list_activities():
    """
    公开接口：活动列表，实时带上 current_count。
    支持多条件组合查询（都可选，不传就不过滤）：

        ?category=文体活动          分类精确匹配
        ?start_date=2026-01-01     只返回「开始日期 >= 该日期」的活动
        ?end_date=2026-12-31       只返回「结束日期 <= 该日期」的活动
        ?min_quota=30              只返回「名额上限 >= 30」的活动
        ?keyword=晚会               名称/地点/描述 模糊搜索
    """
    keyword = (request.args.get("keyword") or "").strip()
    category = (request.args.get("category") or "").strip()
    start_date = (request.args.get("start_date") or "").strip()
    end_date = (request.args.get("end_date") or "").strip()
    min_quota = (request.args.get("min_quota") or "").strip()

    query = Activity.query

    if keyword:
        like = f"%{keyword}%"
        query = query.filter(db.or_(
            Activity.title.ilike(like),
            Activity.location.ilike(like),
            Activity.description.ilike(like),
        ))

    if category:
        if category not in CATEGORIES:
            return jsonify({"error": "category 只能是：" + "、".join(CATEGORIES)}), 400
        query = query.filter(Activity.category == category)

    if start_date:
        query = query.filter(Activity.start_date >= start_date)

    if end_date:
        query = query.filter(Activity.end_date <= end_date)

    if min_quota:
        try:
            min_quota_value = int(min_quota)
        except (TypeError, ValueError):
            return jsonify({"error": "min_quota 必须是整数"}), 400
        query = query.filter(Activity.max_quota >= min_quota_value)

    counts = activity_counts()
    activities = query.order_by(Activity.id.desc()).all()
    return jsonify([a.to_dict(counts.get(a.id, 0)) for a in activities])


@app.route("/api/activities", methods=["POST"])
@admin_required
def create_activity():
    """
    新增活动（仅 admin）。
    请求体：{"title","category","start_date","end_date","location","max_quota","description"}
    """
    data = body()

    title = text(data, "title")
    if not title:
        return jsonify({"error": "活动名称 title 不能为空"}), 400

    category, error = check_category(text(data, "category", 30))
    if error:
        return jsonify({"error": error}), 400

    start_date = text(data, "start_date", 30)
    end_date = text(data, "end_date", 30)
    if start_date and end_date and start_date > end_date:
        return jsonify({"error": "开始日期不能晚于结束日期"}), 400

    max_quota, error = parse_quota(data, default=50)
    if error:
        return jsonify({"error": error}), 400

    activity = Activity(
        title=title[:100],
        category=category,
        start_date=start_date,
        end_date=end_date,
        location=text(data, "location", 100),
        max_quota=max_quota,
        description=text(data, "description", 1000),
        time=text(data, "time", 50),
    )
    db.session.add(activity)
    db.session.commit()
    return jsonify(activity.to_dict(0)), 201


@app.route("/api/activities/<int:activity_id>", methods=["PUT"])
@admin_required
def update_activity(activity_id):
    """修改活动（仅 admin）：传哪个字段改哪个。"""
    activity = db.session.get(Activity, activity_id)
    if activity is None:
        return jsonify({"error": "活动不存在"}), 404

    data = body()
    if not data:
        return jsonify({"error": "请求体不能为空"}), 400

    if "title" in data:
        title = text(data, "title")
        if not title:
            return jsonify({"error": "活动名称 title 不能为空"}), 400
        activity.title = title[:100]

    if "category" in data:
        category, error = check_category(text(data, "category", 30))
        if error:
            return jsonify({"error": error}), 400
        activity.category = category

    if "start_date" in data:
        activity.start_date = text(data, "start_date", 30)
    if "end_date" in data:
        activity.end_date = text(data, "end_date", 30)
    if "location" in data:
        activity.location = text(data, "location", 100)
    if "description" in data:
        activity.description = text(data, "description", 1000)
    if "time" in data:
        activity.time = text(data, "time", 50)
    if "max_quota" in data:
        max_quota, error = parse_quota(data, default=activity.max_quota or 50)
        if error:
            return jsonify({"error": error}), 400
        activity.max_quota = max_quota

    if activity.start_date and activity.end_date and activity.start_date > activity.end_date:
        return jsonify({"error": "开始日期不能晚于结束日期"}), 400

    db.session.commit()
    return jsonify(activity.to_dict())


@app.route("/api/activities/<int:activity_id>", methods=["DELETE"])
@admin_required
def delete_activity(activity_id):
    """删除活动（仅 admin），报名记录一起删。"""
    activity = db.session.get(Activity, activity_id)
    if activity is None:
        return jsonify({"error": "活动不存在"}), 404

    db.session.delete(activity)
    db.session.commit()
    return jsonify({"message": "删除成功", "id": activity_id})


# ===========================================================================
# 八、报名接口（验证码校验）
# ===========================================================================
@app.route("/api/activities/<int:activity_id>/register", methods=["POST"])
def register(activity_id):
    """
    报名（公开）：{"phone": "13800000001", "code": "123456"}

    流程：
      1. 校验验证码（必须是 /api/send_code 刚发给这个手机号的那个）
      2. 用 phone 去 user 表查出学生账号和真实姓名
      3. 校验重复报名（同活动同账号 / 同名）和名额
      4. 把账号、姓名、手机号写入 registration
    """
    activity = db.session.get(Activity, activity_id)
    if activity is None:
        return jsonify({"error": "活动不存在"}), 404

    data = body()
    phone = text(data, "phone", 30)
    code = text(data, "code", 10)

    if not phone:
        return jsonify({"error": "请提供手机号 phone"}), 400
    if not code:
        return jsonify({"error": "请提供验证码 code"}), 400

    ok, error, status = verify_code(phone, code)
    if not ok:
        return jsonify({"error": error}), status

    # 根据手机号查学生（真实姓名和账号都从数据库来，不接受前端传姓名）
    user = User.query.filter_by(phone=phone, role="student").first()
    if user is None:
        return jsonify({"error": "该手机号没有对应的学生账号"}), 404

    # 同活动同账号（或同名）只能报一次
    existed = (
        Registration.query
        .filter_by(activity_id=activity_id)
        .filter(db.or_(
            Registration.username == user.username,
            Registration.name == user.name,
        ))
        .first()
    )
    if existed:
        return jsonify({"error": f"{user.name} 已经报名过这个活动了"}), 409

    # 名额检查
    quota = activity.max_quota if activity.max_quota is not None else 50
    current_count = Registration.query.filter_by(activity_id=activity_id).count()
    if current_count >= quota:
        return jsonify({"error": "名额已满"}), 400

    registration = Registration(
        activity_id=activity_id,
        username=user.username,
        name=user.name,
        phone=phone,
    )
    db.session.add(registration)
    db.session.commit()

    CODES.pop(phone, None)     # 验证码一次性使用

    result = registration.to_dict()
    result["current_count"] = current_count + 1
    result["max_quota"] = quota
    result["remaining"] = max(0, quota - current_count - 1)
    return jsonify(result), 201


@app.route("/api/activities/<int:activity_id>/register", methods=["DELETE"])
def cancel_registration(activity_id):
    """
    取消报名：按姓名删除。
      · 请求体：{"name": "张三"}
      · 或者用查询参数：DELETE /api/activities/1/register?name=张三
    """
    activity = db.session.get(Activity, activity_id)
    if activity is None:
        return jsonify({"error": "活动不存在"}), 404

    data = body()
    name = text(data, "name", 50) or (request.args.get("name") or "").strip()
    if not name:
        return jsonify({"error": "请提供要取消的姓名 name"}), 400

    registration = Registration.query.filter_by(
        activity_id=activity_id, name=name
    ).first()
    if registration is None:
        return jsonify({"error": "没有找到该姓名的报名记录"}), 404

    db.session.delete(registration)
    db.session.commit()

    return jsonify({
        "message": "已取消报名",
        "activity_id": activity_id,
        "name": name,
    })


@app.route("/api/activities/<int:activity_id>/registrations", methods=["GET"])
@admin_required
def list_registrations(activity_id):
    """查看报名名单（仅 admin）；学生访问返回 403 {"error": "无权限"}。"""
    activity = db.session.get(Activity, activity_id)
    if activity is None:
        return jsonify({"error": "活动不存在"}), 404

    rows = (
        Registration.query
        .filter_by(activity_id=activity_id)
        .order_by(Registration.id.desc())
        .all()
    )
    return jsonify([r.to_dict() for r in rows])


# ===========================================================================
# 九、首页与错误处理
# ===========================================================================
@app.route("/", methods=["GET"])
def index():
    return f"""
    <meta charset="utf-8">
    <h1>校园活动管理系统 —— 后端已启动</h1>
    <p>管理员：<b>admin / 123456</b></p>
    <p>学生：<b>stu1 / stu2 / stu3 / stu4</b>，密码都是 <b>123456</b>
       （张三 / 李四 / 王五 / 赵六）</p>
    <p>活动分类：{'、'.join(CATEGORIES)}</p>
    <ul>
      <li><a href="/api/activities">/api/activities</a> 活动列表</li>
      <li><a href="/api/activities?category=文体活动">按分类筛选</a></li>
    </ul>
    """


@app.errorhandler(404)
def handle_404(error):
    return jsonify({"error": "接口不存在"}), 404


@app.errorhandler(405)
def handle_405(error):
    return jsonify({"error": "请求方法不允许"}), 405


# ===========================================================================
# 十、启动
# ===========================================================================
if __name__ == "__main__":
    with app.app_context():
        db.create_all()      # 新库直接建表
        ensure_schema()      # 老库自动补列 + 旧分类转换
        seed_users()         # 补齐测试账号

    app.run(host="127.0.0.1", port=5000, debug=True)