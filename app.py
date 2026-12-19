import os, sys, shutil
import logging
logging.getLogger("charset_normalizer").setLevel(logging.WARNING)
import random
import string
from bleach import clean
from bleach.css_sanitizer import CSSSanitizer
from bs4 import BeautifulSoup
from db_init import db
from models import User, NewsArticle, NewsComment, Message, ChatMessage, Reaction, Veganism
from models.reactions import reaction_user
from datetime import datetime, timedelta, timezone
from dateutil import parser
import re, requests
import subprocess
from itsdangerous import URLSafeTimedSerializer
from markupsafe import Markup
from functools import wraps
from sqlalchemy import desc
from sqlalchemy.exc import IntegrityError
from flask import Flask, render_template, request, redirect, url_for, flash, session, abort, send_from_directory, Response, jsonify, g, Blueprint
from flask_login import current_user, login_user, login_required, logout_user, LoginManager
from flask_socketio import SocketIO, emit, join_room
from flask_migrate import Migrate
from flask_wtf.csrf import CSRFProtect, generate_csrf
from flask_mail import Mail
from flask_mail import Message as flask_message
from utils.metadata_scraper import extract_metadata
from urllib.parse import urlparse, urlunparse
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename
from utils.metadata_scraper import try_youtube_scrape
from utils.email_utils import confirm_verification_token, send_verification_email
from dotenv import load_dotenv
load_dotenv()

app = Flask(__name__)
from utils.media_paths import get_media_path
app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024  # 30MB
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'fallback_dev_key')
app.config['SESSION_COOKIE_SECURE'] = True  # Required for HTTPS-only cookies
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'  # Good default for login forms
app.config['SESSION_COOKIE_HTTPONLY'] = True  # Prevents JavaScript from accessing session cookie

app.config['MAIL_SERVER'] = os.environ.get('MAIL_SERVER', 'smtp.zoho.com')
app.config['MAIL_PORT'] = int(os.environ.get('MAIL_PORT', 587))
app.config['MAIL_USE_TLS'] = os.environ.get('MAIL_USE_TLS', 'True').lower() in ['true', '1']
app.config['MAIL_USERNAME'] = os.environ.get('MAIL_USERNAME')
app.config['MAIL_PASSWORD'] = os.environ.get('MAIL_PASSWORD')
app.config['MAIL_DEFAULT_SENDER'] = os.environ.get('MAIL_DEFAULT_SENDER')

serializer = URLSafeTimedSerializer(app.config['SECRET_KEY'])

mail = Mail(app)
basedir = os.path.abspath(os.path.dirname(__file__))
if os.environ.get("FLASK_ENV") == "production":
    app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL')
else:
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.join(basedir, 'site.db')

print("Using DB:", app.config['SQLALCHEMY_DATABASE_URI'])

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            flash("Please log in to continue.")
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=12)
app.config['WTF_CSRF_TIME_LIMIT'] = None
csrf = CSRFProtect(app)

import sqlalchemy as sa
from sqlite3 import Connection as SQLite3Connection

@sa.event.listens_for(sa.engine.Engine, "connect")
def enable_sqlite_foreign_keys(dbapi_connection, connection_record):
    if isinstance(dbapi_connection, SQLite3Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.close()

db.init_app(app)

login_manager = LoginManager()
login_manager.init_app(app)

login_manager.session_protection = "strong"
login_manager.login_view = 'login'

migrate = Migrate(app, db)
socketio = SocketIO(app, cors_allowed_origins="*")

@login_manager.user_loader
def load_user(user_id):
    user = User.query.get(int(user_id))
    if user and not user.locked:
        return user
    return User.query.get(int(user_id))

@app.before_request
def update_user_last_active():
    user_id = session.get('user_id')
    if user_id:
        user = User.query.get(user_id)
        if user:
            if current_user.is_authenticated and user.locked:
                logout_user()
                if 'locked_flash_sent' not in session:
                    flash("Your account has been locked.", "error")
                    session['locked_flash_sent'] = True
                if request.endpoint != 'login':
                    return redirect(url_for('login'))

            now = datetime.now(timezone.utc)
            if not user.last_active or (
                now - user.last_active.replace(tzinfo=timezone.utc)
            ).total_seconds() > 30:
                user.last_active = now
                user.current_page = request.path  # optional
                db.session.commit()

            g.current_user = user

@app.route('/media/<path:filename>')
def media(filename):
    full_media_path = get_media_path()  # Base: /mnt/storage
    print("Serving from:", full_media_path, "Filename:", filename)
    return send_from_directory(full_media_path, filename)

from routes import bp_archive_x
app.register_blueprint(bp_archive_x)

@app.route('/archive-x-warning')
def archive_x_warning():
	return render_template('archive-x-warning.html')

def get_online_users():
    app.logger.info('Handler reached')
    threshold = datetime.now(timezone.utc) - timedelta(minutes=15)
    return User.query.filter(User.last_active >= threshold).all()

def get_offline_users():
    threshold = datetime.now(timezone.utc) - timedelta(minutes=15)
    return User.query.filter(
        sa.or_(User.last_active < threshold, User.last_active == None)
    ).all()

@app.route('/active-users')
@login_required
def active_users(): 
    online = get_online_users()
    offline = get_offline_users()
    def user_data(user):
        return {
            'id': user.id,
            'username': user.username,
            'display_name': user.display_name or user.username,
            'bio': user.bio or "No bio available",
            'avatar_url': url_for('media', filename=f'avatars/{user.avatar_filename}') if user.avatar_filename else url_for('media', filename='avatars/default_avatar.png')
        }
    return jsonify({
        'online': [user_data(u) for u in online],
        'offline': [user_data(u) for u in offline],
})

@app.route('/sitemap.xml')
def sitemap():
    urls = []
    
    # Static pages
    static_pages = [
        '/',
        '/news',
        '/archive-x',
        '/archive-x-warning',
        # '/media',
        '/environment',
        '/veganism',
        '/about',
    ]
    for page in static_pages:
        urls.append(f'https://social-democracy.net{page}')
    
    # Tweet archive URLs
    tweet_ids = db.session.execute(sa.text('SELECT tweet_id FROM tweet_archive')).scalars().all()
    for tweet_id in tweet_ids:
        urls.append(f'https://social-democracy.net/archive-x?focus={tweet_id}')
    
    # News article URLs
    article_ids = db.session.execute(sa.text('SELECT id FROM news_article')).scalars().all()
    for article_id in article_ids:
        urls.append(f'https://social-democracy.net/news?article={article_id}')
    
    xml_lines = ['<?xml version="1.0" encoding="UTF-8"?>']
    xml_lines.append('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">')
    for url in urls:
        xml_lines.append(f'  <url><loc>{url}</loc></url>')
    xml_lines.append('</urlset>')
    
    return Response('\n'.join(xml_lines), mimetype='application/xml')

@app.route('/')
def home():
    return render_template('home.html')

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
POETRY_BIN = os.environ.get("POETRY_BIN", "/home/doug/.local/bin/poetry")
USE_SQLITE = app.config['SQLALCHEMY_DATABASE_URI'].startswith('sqlite')

def launch_metadata_scrape(article_id: int, url: str, USE_SQLITE: bool) -> None:
	"""
	Prod (Postgres): run via systemd-run + poetry
	Dev (SQLite): run the module with the active interpreter (works on Windows)
	"""
	try:
		if not USE_SQLITE and shutil.which("systemd-run"):
			cmd = [
				"systemd-run", "--user", "--scope",
				"-p", "MemoryMax=500M",
				"--working-directory", BASE_DIR,
				POETRY_BIN, "run", "python", "-m", "utils.scraper_worker",
				str(article_id), url,
			]
			subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
		else:
			# Dev / SQLite (and any environment without systemd): run with current venv
			cmd = [sys.executable, "-m", "utils.scraper_worker", str(article_id), url]
			subprocess.Popen(
				cmd,
				cwd=BASE_DIR,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
			)
	except FileNotFoundError:
		logging.exception("Scraper spawn failed (file not found)")
	except Exception:
		logging.exception("Scraper spawn failed")

@app.route('/news', methods=['GET', 'POST'])
def news():
	if request.method == 'POST':
		if not session.get('user_id'):
			flash("You must be logged in to post an article.", "danger")
			return redirect(url_for('news'))

		url = request.form['url']
		
		existing_article = NewsArticle.query.filter_by(url=url).first()
		if existing_article:
			flash("This article has already been submitted.", "danger")
			return redirect(url_for('news'))

		category = request.form.get('category', '').strip()
		metadata = extract_metadata(url)
		published_str=metadata.get("published", "")
		needs_scrape = metadata.get("needs_scrape", False)
		
		# scrape_id = request.args.get("scrape", type=int)

		article = NewsArticle(
			url=url,
			category=category,
			title=metadata["title"],
			description=metadata["description"],
			image_url=metadata["image_url"],
			authors=metadata["authors"],
			published = parser.parse(published_str).date() if published_str else None,
			source=metadata["source"],
			needs_scrape=needs_scrape,
			user_id=session.get("user_id")
		)
		db.session.add(article)
		db.session.commit()
		flash("Article submitted successfully!", "success")

		# Background metadata scrape
		if needs_scrape:
			launch_metadata_scrape(article.id, url, USE_SQLITE)
			return redirect(url_for("news", category=article.category, article=article.id, scrape=article.id))
		else:
			return redirect(url_for("news", category=article.category, article=article.id))

		# if needs_scrape:
		# 	subprocess.Popen([
		# 	"systemd-run", "--user", "--scope",
		# 	"-p", "MemoryMax=500M",
		# 	"--working-directory=/home/doug/social-democracy-network",
		# 	"/home/doug/.local/bin/poetry", "run", "python", "utils/scraper_worker.py",
		# 	str(article.id), url
		# ])
		# if needs_scrape:
		# 	return redirect(url_for("news", category=article.category, article=article.id, scrape=article.id))
		# else:
		# 	return redirect(url_for("news", category=article.category, article=article.id))

	# GET logic
	selected_category = request.args.get('category')
	highlight_id = request.args.get("article", type=int)
	scrape_id = request.args.get("scrape", type=int)
	sort_order = request.args.get('sort', 'desc')
	raw_limit = request.args.get('limit', '20')
	order_func = NewsArticle.published.asc() if sort_order == 'asc' else NewsArticle.published.desc()

	if selected_category:
		articles_query = NewsArticle.query \
			.filter_by(category=selected_category) \
			.filter(NewsArticle.id != highlight_id) \
			.order_by(NewsArticle.published.desc())
	else:
		articles_query = NewsArticle.query \
			.filter(NewsArticle.id != highlight_id) \
			.order_by(NewsArticle.published.desc())
    
	try:
		limit_int = None if raw_limit == 'all' else max(1, int(raw_limit))
	except ValueError:
		limit_int = 20

	articles_query = articles_query.order_by(order_func)
    
	if limit_int is not None:
		articles = articles_query.limit(limit_int).all()
	else:
		articles = articles_query.all()
    
	if sort_order == 'asc':
		articles.reverse()

	highlighted = None
	try:
		highlight_id_int = int(highlight_id) if highlight_id is not None else None
		if highlight_id_int is not None:
			highlighted = NewsArticle.query.get(highlight_id_int)
			if highlighted:
				articles.insert(0, highlighted)
	except (ValueError, TypeError):
		highlighted = None

	if selected_category and selected_category.isdigit():
			count = (db.session.query(sa.func.count(NewsArticle.id))
			.filter(sa.extract('year', NewsArticle.published) == int(selected_category))
			.scalar())
	else:
		count = len(articles)

	for article in articles:
		if "youtube.com" in article.url or "youtu.be" in article.url:
			scraped = extract_metadata(article.url)
			if scraped and scraped.get("embed_html"):
				article.embed_html = scraped["embed_html"]

	if USE_SQLITE:
		reactions = (
			db.session.query(
				Reaction.article_id,
				Reaction.target_id,
				Reaction.emoji,
				sa.func.group_concat(reaction_user.c.user_id).label("user_ids"),
			)
			.join(reaction_user, Reaction.id == reaction_user.c.reaction_id)
			.filter(Reaction.target_type == "news")
			.group_by(Reaction.article_id, Reaction.target_id, Reaction.emoji)
			.all()
		)
		def norm_ids(v):
			if not v:
				return []
			return [int(uid) for uid in str(v).split(",") if uid]
	else:
		reactions = (
			db.session.query(
				Reaction.article_id,
				Reaction.target_id,
				Reaction.emoji,
				sa.func.array_agg(reaction_user.c.user_id).label("user_ids"),
			)
			.join(reaction_user, Reaction.id == reaction_user.c.reaction_id)
			.filter(Reaction.target_type == "news")
			.group_by(Reaction.article_id, Reaction.target_id, Reaction.emoji)
			.all()
		)
		def norm_ids(v):
			return [int(uid) for uid in (v or [])]

	# --- build reaction_map (always runs, even if reactions == []) ---
	from collections import defaultdict

	reaction_map_dd = defaultdict(list)

	for r in reactions:
		# XOR: exactly one of these should be set
		key = f"news:a:{r.article_id}" if r.article_id is not None else f"news:c:{r.target_id}"
		reaction_map_dd[key].append({
			"emoji": r.emoji,
			"user_ids": norm_ids(r.user_ids),
			"article_id": r.article_id,
			"target_id": r.target_id,
		})

	reaction_map = dict(reaction_map_dd)
    
	user_map = {
		user.id: {
			"display_name": user.display_name,
			"username": user.username,
		}
		for user in db.session.query(User.id, User.display_name, User.username).all()
	}
	print('user_map ', user_map)

	return render_template(
		'news.html',
		articles=articles,
		is_admin=is_admin,
		highlight_id=highlight_id,
		scrape_id=scrape_id,
		article_to_highlight=highlighted,
		selected_category=selected_category,
		count=count,
		reaction_map=reaction_map,
		user_map=user_map
	)

# @app.route('/activism')
# def activism():
#     return render_template('activism.html')

@app.route('/environment')
def environment():
    return render_template('environment.html')

@app.route('/veganism', methods=['GET'])
def veganism():
    vposts = (
        Veganism.query
        .outerjoin(NewsArticle, Veganism.content == NewsArticle.url)
        .order_by(
            NewsArticle.published.desc().nullslast(),  # newest published first
            Veganism.id.desc(),                        # tie-breaker, stable order
        )
        .all()
    )
    print('***Veganism Messages***', 'Posts: ', vposts)
    return render_template("veganism.html", vposts=vposts)

@app.route('/veganism/send', methods=['POST'])
def veganism_send():
    print('****Veganism send hit****')
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()

    if not url:
        return jsonify(success=False, error='Error: Missing URL!'), 400
    
    if Veganism.query.filter_by(content=url).all():
        return jsonify(success=False, error='Error: URL already submitted!'), 400
    else: 
        new_row = Veganism(
            user_id=current_user.id,
            content=url,
            file_url='',
            file_name='',
            message_type='',
            timestamp=datetime.now(timezone.utc)
        )

        db.session.add(new_row)
        db.session.commit()
        print('*********Adding new row to DB: ', new_row, new_row.id)

    return jsonify(success=True, post_id=new_row.id, url=url), 200

# @app.route('/media_library')
# def media_library():
#     return render_template('media.html')

@app.route('/about')
def about():
    return render_template('about.html')

@app.route('/profile')
@login_required
def profile():
    return render_template('profile.html', user = current_user)

@app.route("/api/year-overview")
def year_overview():
	year = request.args.get("year", type=int)
	if not year:
		return jsonify({"error": "Missing year parameter"}), 400

	# Efficient: filter directly in the database
	articles = (NewsArticle.query
		.filter(sa.extract('year', NewsArticle.published) == year)
		.order_by(NewsArticle.published.desc())
		.all())
    
	result = {
		"count": len(articles),  # total articles for the year
		"articles": [{
			"id": a.id,
			"title": a.title,
			"url": a.url,
			"published": a.published.isoformat(),  # "YYYY-MM-DD"
		} for a in articles]
	}

	return jsonify(result)

@app.route('/upload_avatar', methods=['POST'])
@login_required
def upload_avatar():
	MAX_FILE_SIZE = 8 * 1024 * 1024
	if request.content_length is not None and request.content_length > MAX_FILE_SIZE:
		flash("Upload failed, file is too large!", "danger")
		return jsonify({"success": False, "error": "File too large (max 16 MB)"}), 400

	file = request.files.get('avatar')
	if file and allowed_file(file.filename):
		ext = file.filename.rsplit('.', 1)[1].lower()
		filename = f"{current_user.username}.{ext}"
		path = get_media_path('avatars', filename)
		file.save(path)

		current_user.avatar_filename = filename
		db.session.commit()
		flash("Avatar updated", "success")
	return redirect(url_for('profile'))

@app.route('/admin/upload_avatar/<int:user_id>', methods=['POST'])
@login_required
def admin_upload_avatar(user_id):
    if not current_user.is_admin:
        abort(403)

    user = User.query.get_or_404(user_id)
    file = request.files.get('avatar')

    if file and allowed_file(file.filename):
        ext = file.filename.rsplit('.', 1)[1].lower()
        filename = f"{user.username}.{ext}"
        path = get_media_path('avatars', filename)
        file.save(path)

        user.avatar_filename = filename
        db.session.commit()

        flash(f"Updated avatar for {user.username}", "success")
    else:
        flash("Invalid file format", "error")

    return redirect(url_for('admin_tools'))

@app.route('/update_display_name', methods=['POST'])
@login_required
def update_display_name():
    new_name = request.form.get('display_name', '').strip()
    
    try:
        current_user.display_name = new_name
        db.session.commit()
        flash('Display name updated successfully.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Failed to update display name: {e}', 'danger')

    return redirect(url_for('profile'))

@app.route('/update_bio', methods=['POST'])
@login_required
def update_bio():
    current_user.bio = request.form.get('bio', '')
    db.session.commit()
    flash("Profile updated.", "success")
    return redirect(url_for('profile'))

@app.route('/profile_change_password', methods=['POST'])
@login_required
def profile_change_password():
    new = request.form.get('new_password')
    confirm = request.form.get('confirm_password')

    if new != confirm:
        flash("Passwords do not match.", "danger")
        return redirect(url_for('profile'))

    if len(new) < 8:
        flash("Password must be at least 8 characters long.", "danger")
        return redirect(url_for('profile'))

    current_user.set_password(new)
    db.session.commit()
    flash("Password changed", "success")
    return redirect(url_for('profile'))

@app.route('/delete_account', methods=['POST'])
@login_required
def delete_account():
    user_id_from_form = request.form.get('user_id')
    if str(current_user.get_id()) != user_id_from_form:
        flash("Invalid request.", "error")
        return redirect(url_for('profile', username=current_user.username))

    user = current_user._get_current_object()
    db.session.delete(user)
    db.session.commit()
    logout_user()
    session.clear()
    flash("Your account has been deleted.", "success")
    return redirect(url_for('home'))

@socketio.on("toggle_reaction", namespace="/reactions")
@login_required
def toggle_reaction(data):
	print("Toggle reaction called")

	emoji = data.get("emoji")
	emote_title = data.get("emote_title")
	target_type = data.get('target_type')
	action = data.get("action")
	user_id = data.get("user_id")
	user_ids = data.get("user_ids")

	print('Data received in toggle_reaction:', data)

	def _norm(v):
		if v in (None, "", "null"):
			return None
		try:
			return int(v)
		except (TypeError, ValueError):
			return None

	article_id = _norm(data.get("article_id"))
	target_id  = _norm(data.get("target_id"))

	# XOR: exactly one must be set
	if bool(article_id) == bool(target_id):
		return {"error": "One of article_id or target_id is required"}, 400
	if not emoji or not target_type or action not in {"add", "remove"}:
		return {"error": "Bad payload"}, 400

	# single filter for both cases
	filters = {"emoji": emoji, "target_type": target_type}
	if article_id is not None:
		filters["article_id"] = article_id
	else:
		filters["target_id"] = target_id

	reaction = Reaction.query.filter_by(**filters).first()

	if action == "add":
		if reaction is None:
			reaction = Reaction(**filters)
			db.session.add(reaction)
		if current_user not in reaction.users:
			reaction.users.append(current_user)

	elif action == "remove":
		if reaction:
			if current_user in reaction.users:
				reaction.users.remove(current_user)
			if not reaction.users:
				db.session.delete(reaction)

	try:
		db.session.commit()
	except IntegrityError:
		# in case two clients add the same reaction at once; fetch the winner
		db.session.rollback()
		reaction = Reaction.query.filter_by(**filters).first()
		user_ids = [] if not reaction else [u.id for u in reaction.users]
        
	print('Emit reaction_update: ', 'emoji: ', emoji, 'emote_title: ', emote_title, ' | target_type: ',  target_type, ' | action: ', action,   
			' | user id: ', user_id, ' | user_ids: ', user_ids, ' | target id: ', target_id, ' | article_id: ', article_id)
    
	socketio.emit(
		"reaction_update",
		{
			"emoji": emoji,
            "emote_title": emote_title,
			"target_type": target_type,
			"action": action,
			"user_id": current_user.id,
			"user_ids": user_ids,
            "target_id": target_id,
			"article_id": article_id,
		},
		namespace="/reactions",
		include_self=False
	)

	return {"ok": True}, 200


@app.route('/check_metadata_status/<int:article_id>')
def check_metadata_status(article_id):
    article = NewsArticle.query.get(article_id)
    if not article:
        return {"status": "not_found"}, 404

    complete = article and not article.needs_scrape and article.title and article.description != f"Blocked by {article.source}"
    if complete:
        return {"status": "ready"}

    return {"status": "pending"}

@app.route("/chat")
@login_required
def chat():
    messages = ChatMessage.query.order_by(ChatMessage.timestamp.asc()).all()

    # Use `group_concat` on SQLite and `array_agg` on Postgres
    if app.config['SQLALCHEMY_DATABASE_URI'].startswith("sqlite"):
        reactions = (
            db.session.query(
                Reaction.target_id,
                Reaction.emoji,
                sa.func.count(Reaction.id).label("reactionCount"),
                sa.func.group_concat(reaction_user.c.user_id).label("user_ids"),
            )
            .join(reaction_user, Reaction.id == reaction_user.c.reaction_id)
            .filter(Reaction.target_type == "chat")
            .group_by(Reaction.target_id, Reaction.emoji)
            .all()
        )

        # Convert the user_ids string into list of ints (safe for empty strings)
        reaction_map = {}
        for r in reactions:
            key = f"chat:{r.target_id}"  # Use string key from the beginning

            if key not in reaction_map:
                reaction_map[key] = []

            user_ids = [int(uid) for uid in r.user_ids.split(",")] if r.user_ids else []

            reaction_map[key].append({
                "emoji": r.emoji,
                "user_ids": user_ids,
                "target_id": r.target_id,
            })
    else:
        # Assume Postgres
        reactions = (
            db.session.query(
                Reaction.target_id,
                Reaction.emoji,
                sa.func.count(Reaction.id).label("reactionCount"),
                sa.func.array_agg(reaction_user.c.user_id).label("user_ids"),
            )
            .join(reaction_user, Reaction.id == reaction_user.c.reaction_id)
            .filter(Reaction.target_type == "chat")
            .group_by(Reaction.target_id, Reaction.emoji)
            .all()
        )

        reaction_map = {}
        for r in reactions:
            key_str = f"chat:{r.target_id}"
            if key_str not in reaction_map:
                reaction_map[key_str] = []
            
            user_ids = [int(uid) for uid in r.user_ids] if r.user_ids else []

            reaction_map[key_str].append({
                "emoji": r.emoji,
                "user_ids": r.user_ids,
                "target_id": r.target_id,
            })

    user_map = {
        user.id: {
            "display_name": user.display_name,
            "username": user.username,
        }
        for user in db.session.query(User.id, User.display_name, User.username).all()
    }
    print('***Chat Payload***', 'messages: ', messages, 'user_map: ', user_map, ' | reaction_map: ', reaction_map)

    return render_template("chat.html", messages=messages, reaction_map=reaction_map, user_map=user_map)

@app.route("/chat_intro")
def chat_intro():
    return render_template("chat_intro.html", messages=messages)

@app.route('/.well-known/matrix/<path:filename>')
def well_known_matrix(filename):
    full_path = os.path.join(app.root_path, 'static', '.well-known', 'matrix')
    with open(os.path.join(full_path, filename)) as f:
        contents = f.read()
    response = Response(contents, mimetype='application/json')
    response.headers['Access-Control-Allow-Origin'] = '*'
    return response

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        flash('New registrations are temporarily disabled', 'danger')
        # username = request.form['username']
        # email = request.form['email']
        # password = request.form['password']
        # confirm_password = request.form['confirm_password']

        # # Basic password rules
        # if len(password) < 8 or not re.search(r'[A-Za-z]', password) or not re.search(r'\d', password):
        #     flash('Password must be at least 8 characters long and contain both letters and numbers.', 'danger')
        #     return redirect(url_for('register'))

        # if password != confirm_password:
        #     flash('Passwords do not match.', 'danger')
        #     return redirect(url_for('register'))

        # # Check if user exists
        # if User.query.filter((User.username == username) | (User.email == email)).first():
        #     flash('Username or email already taken.')
        #     return redirect(url_for('register'))

        # user = User(username=username, email=email)
        # user.set_password(password)
        # db.session.add(user)
        # db.session.commit()

        # from utils.email_utils import send_verification_email
        # send_verification_email(user, mail)

        # # flash('Registration successful. Please check your email to verify your account.', 'info')
        # return redirect(url_for('login'))

    return render_template('register.html')

@app.route('/messages', methods=['GET'])
@app.route('/messages/<username>', methods=['GET'])
@login_required
def messages(username=None):
    user_id = session.get("user_id")

    recipient = None  # initialize here in case it's used below

    if username:
        recipient = User.query.filter_by(username=username).first_or_404()

    conversations = User.query.join(
        Message,
        ((Message.sender_id == User.id) & (Message.recipient_id == user_id)) |
        ((Message.recipient_id == User.id) & (Message.sender_id == user_id))
    ).filter(User.id != user_id).distinct().all()

    # Get all other users for the dropdown
    all_users = User.query.filter(User.id != user_id).order_by(User.username).all()

    messages = []

    # If a recipient was selected (or just messaged), show the thread
    if recipient:
        messages = Message.query.filter(
            ((Message.sender_id == user_id) & (Message.recipient_id == recipient.id)) |
            ((Message.sender_id == recipient.id) & (Message.recipient_id == user_id))
        ).order_by(Message.timestamp).all()

        # Mark as read
        for msg in messages:
            if msg.recipient_id == user_id and not msg.read:
                msg.read = True
        db.session.commit()

    return render_template(
        'messages.html',
        users=all_users,
        messages=messages,
        recipient=recipient,
        conversations=conversations
    )

@app.route('/clear-notifs', methods=['POST'])
@login_required
def clear_notifs():
    user_id = session.get('user_id')
    if user_id:
        messages = Message.query.filter(
            Message.recipient_id == user_id,
            Message.read == False
        ).all()
        for msg in messages:
            msg.read = True
        db.session.commit()
        return {'success': True}
    return {'success': False}, 400

@app.route('/api/debug_message_ids')
def debug_ids():
    return jsonify([m.id for m in Message.query.all()])

def ts_for_client(dt):
	if dt is None:
		return None
	# make it UTC, drop fractions, add Z
	if dt.tzinfo is None:
		dt = dt.replace(tzinfo=timezone.utc)
	else:
		dt = dt.astimezone(timezone.utc)
	return dt.isoformat(timespec='seconds').replace('+00:00', 'Z')

@app.route('/api/send_message', methods=['POST'])
@login_required
def api_send_message():
    print('SENDING MESSAGE')
    user_id = session.get("user_id")
    recipient_id = request.form.get('recipient_id', type=int)
    
    raw_content = request.form.get('content', '').strip()
    content = sanitize_comment_html(raw_content)

    msg = Message(sender_id=user_id, recipient_id=recipient_id, content=content)
    db.session.add(msg)
    db.session.flush()
    db.session.refresh(msg)
    db.session.commit()

    from datetime import timezone

    # emit WebSocket notification to recipient
    print('Emit message notification', 'type: ', 'message', 'from: ', getattr(current_user, 'display_name', 'Unknown'),
          'chat_id: ', msg.chat_id if hasattr(msg, 'chat_id') else None, 'message: ', msg.content, 'timestamp: ', msg.timestamp.isoformat(),
          'room: ', f'user_{recipient_id}')

    socketio.emit(
        'new_notification',
        {
            "type": "message",
            "from": getattr(current_user, 'display_name', 'Unknown'),
            "chat_id": msg.chat_id if hasattr(msg, 'chat_id') else None,
            "message": msg.content,
            "timestamp": ts_for_client(msg.timestamp),
            "unread_count": 1  # optional, you could query the actual count
        },
        namespace='/notifications',
        room=f'user_{recipient_id}'
    )

    debug_ids()

    return jsonify ({
        "success": True,
        "message": {
            "id": msg.id,
            "content": msg.content,
            "timestamp": msg.timestamp.strftime("%m-%d-%Y %H:%M"),
            "sender": {
                "id": user_id,
                "display_name": getattr(current_user, "display_name", None),
                "username": getattr(current_user, "username", "Unknown")
            }
        }
    })

@app.route("/api/delete_im/<int:message_id>", methods=["DELETE"])
@login_required
def delete_im(message_id):
    user_id = session.get("user_id")
    print(f"Attempting to delete message ID: {message_id}")
    print(f"Current user ID: {user_id}")
    msg = Message.query.get(message_id)

    if not msg:
        print("Message not found!")
        return jsonify(success=False, error="Not found"), 404
 
    if msg.sender_id != current_user.id and not current_user.is_admin:
        return jsonify(success=False, error="Unauthorized"), 403

    room_name = f"thread_{min(msg.sender_id, msg.recipient_id)}_{max(msg.sender_id, msg.recipient_id)}"

    print(f"🧨 Broadcasting delete_message to /messages room: {room_name}")
    socketio.emit(
        'delete_message',
        {'message_id': message_id},
        room=room_name,
        namespace='/messages'
    )

    db.session.delete(msg)
    db.session.commit()
    return jsonify(success=True)

@app.route("/api/unread_count")
@login_required
def unread_count():
    user_id = session["user_id"]
    count = Message.query.filter_by(recipient_id=user_id, read=False).count()
    return jsonify(count=count)

@app.route('/api/unread_notifications')
@login_required
def unread_notifications():
    messages = Message.query.filter_by(recipient_id=current_user.id, read=False).order_by(Message.timestamp.desc()).all()
    result = [
        {
            "from": m.sender.display_name or m.sender.username,
            "message": m.content,
            "timestamp": m.timestamp.strftime("%Y-%m-%d %H:%M:%S")
        }
        for m in messages
    ]
    return jsonify(result)

@app.template_filter('datetimeformat')
def datetimeformat(value, format="%B %d, %Y"):
    try:
        return value.strftime(format)
    except (AttributeError, ValueError, TypeError):
        return value

@app.route('/update_category/<int:article_id>', methods=['POST'])
@login_required
def update_article_category(article_id):
    if not current_user.is_admin:
        abort(403)

    new_category = request.form.get('new-category', '').strip()
    article = NewsArticle.query.get_or_404(article_id)
    article.category = new_category
    db.session.commit()
    flash('Category updated successfully.', 'success')
    print(f"New category submitted: {new_category}")
    return redirect(url_for('news'))

@app.before_request
def log_incoming_request():
    print("Request received:", request.method, request.path)

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

def allowed_file(filename):
    return '.' in filename and \
           filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

@app.route('/edit_article/<int:article_id>', methods=['POST'])
@login_required
def edit_article(article_id):
    if not is_admin():
        abort(403)

    article = NewsArticle.query.get_or_404(article_id)
    article.title = request.form.get('title') or article.title
    article.source = request.form.get('source') or article.source
    article.description = request.form.get('description') or article.description
    article.authors = request.form.get('authors') or article.authors
    article.archive_url = request.form.get('archive_url') or article.archive_url
    article.image_url = request.form.get('image_url') or article.image_url
    pub = request.form.get('published')
    if pub:
        try:
            article.published = datetime.strptime(pub, "%Y-%m-%d").date()
        except ValueError:
            flash("Invalid date format. Use YYYY-MM-DD.", "danger")
    print(f"Raw form image_url: {request.form.get('image_url')}")
    db.session.commit()
    flash("Article updated.", "success")
    return redirect(url_for("news", category=article.category, article=article.id))

def is_admin():
    return current_user.is_authenticated and current_user.is_admin

@app.route('/verify/<token>')
def verify_email(token):
    email = confirm_verification_token(token)
    if not email:
        flash('Invalid or expired verification link.', 'danger')
        return redirect(url_for('login'))

    user = User.query.filter_by(email=email).first_or_404()

    if user.email_verified:
        flash('Your email is already verified. You can log in.', 'info')
    else:
        user.email_verified = True
        db.session.commit()
        flash('Email verified successfully! You may now log in.', 'success')

    return redirect(url_for('login'))

@app.route('/resend_verification_email', methods=['GET', 'POST'])
def resend_verification_email():
    if request.method == 'POST':
        email = request.form.get('email')
        user = User.query.filter_by(email=email).first()

        if not user:
            flash('No account found with that email.', 'danger')
        elif user.email_verified:
            flash('Email is already verified.', 'info')
        else:
            send_verification_email(user, mail)
            flash('Verification email resent.', 'success')

        return redirect(url_for('register.html'))

    return render_template('register.html')

@app.route('/admin_tools')
@login_required
def admin_tools():
    if not current_user.is_admin:
        abort(403)  # Forbidden
    users = User.query.all()
    return render_template('admin_tools.html', users=users)


def sanitize_comment_html(raw_html):
    allowed_tags = ['img', 'br',]
    allowed_attributes = {
        'img': ['width', 'height', 'src', 'alt', 'class', 'style'],
    }
    css_sanitizer = CSSSanitizer(allowed_css_properties=['width', 'height', 'vertical-align'])

    return clean(
        raw_html,
        tags=allowed_tags,
        attributes=allowed_attributes,
        strip=True,
        css_sanitizer=css_sanitizer,
    )

@app.route('/comment/<int:article_id>', methods=['POST'])
@login_required
def add_comment(article_id):

	raw_html = request.form['comment-content']
	cleaned_html = sanitize_comment_html(raw_html)

	parent_id = request.form.get('parent_id')
	if parent_id:
		parent_id = int(parent_id)

	if cleaned_html:
		comment = NewsComment(
			content=cleaned_html,
			article_id=article_id,
			user_id=current_user.get_id(),
			parent_id=parent_id if parent_id else None,
		)

		content_html = comment.formatted_content()

		db.session.add(comment)
		db.session.commit()

		payload = {
			"comment_id": comment.id,
			"article_id": article_id,
			"parent_id": parent_id,
			"avatar_filename": current_user.avatar_filename,
			"user_id": int(current_user.get_id()),
			"username": current_user.username,
			"display_name": current_user.display_name,
			"content_html": content_html,
			"timestamp": ts_for_client(comment.timestamp),
    		"created_at": ts_for_client(comment.timestamp)
		}
		socketio.emit(
			"new_comment",
			payload,
			namespace="/news_comments",
			include_self=True
		)

		return jsonify({"ok": True, "comment_id": comment.id})

def reactions_q_for_comment(comment_id: int):
    return (Reaction.query
            .filter(Reaction.target_type == "news",
                    Reaction.target_id == comment_id))

def get_comment_subtree_ids(root_id: int) -> list[int]:
    sql = sa.text("""
        WITH RECURSIVE sub(id) AS (
            SELECT :root
            UNION ALL
            SELECT nc.id
            FROM news_comment AS nc
            JOIN sub s ON nc.parent_id = s.id
        )
        SELECT id FROM sub
    """)
    return db.session.execute(sql, {"root": root_id}).scalars().all()

# --- bulk-delete reactions for a set of comment ids
def purge_reactions_for_comments(comment_ids: list[int], target_type: str = "news") -> None:
    if not comment_ids:
        return
    (Reaction.query
        .filter(Reaction.target_type == target_type,
                Reaction.target_id.in_(comment_ids))
        .delete(synchronize_session=False))

# Only delete files that look like your generated names: "abc12_newsimg001.jpg"
_IMG_NAME_RE = re.compile(r'^[a-z0-9]{5}_newsimg\d{3}\.[a-z0-9]+$', re.I)

# Find /media/news/<filename> in HTML
IMG_SRC_RE = re.compile(
	r'src=["\'](?:https?://[^"\']+)?/media/news/([^"\'>]+)["\']',
	re.I
)

def extract_news_filenames(html: str) -> list[str]:
	if not html:
		return []
	return [m for m in IMG_SRC_RE.findall(html or '') if _IMG_NAME_RE.match(m)]

def safe_unlink_news(filename: str) -> bool:
	# Prevent traversal and enforce our naming contract
	if not _IMG_NAME_RE.match(filename):
		return False
	path = get_media_path("news", secure_filename(filename))
	try:
		if os.path.isfile(path):
			os.remove(path)
			return True
	except Exception:
		print('Failed to remove ', path)
		pass
	return False

def collect_comment_images(comment_ids: list[int]) -> set[str]:
	# Pull raw HTML bodies for all ids
	rows = db.session.execute(
		sa.select(NewsComment.content).where(NewsComment.id.in_(comment_ids))
	).scalars().all()
	found: set[str] = set()
	for html in rows:
		for name in extract_news_filenames(html):
			found.add(name)
	return found

@app.route("/delete_comment/<int:comment_id>", methods=["POST"])
@login_required
def delete_comment(comment_id):
	comment = NewsComment.query.get_or_404(comment_id)

	# perms
	if int(current_user.get_id()) != comment.user_id and not is_admin():
		return jsonify({"ok": False, "error": "forbidden"}), 403

	article_id = comment.article_id
	ids = get_comment_subtree_ids(comment.id)   # parent + descendants
	descendant_ids = [i for i in ids if i != comment.id]

	# Collect file names *before* we delete the rows
	to_unlink = collect_comment_images(ids)

	try:
		purge_reactions_for_comments(ids, "news")
		db.session.delete(comment)  # replies removed via ON DELETE CASCADE
		db.session.commit()
	except Exception:
		db.session.rollback()
		app.logger.exception("delete_comment failed")
		return jsonify({"ok": False, "error": "server_error"}), 500

	# Unlink after successful commit (best effort)
	for name in to_unlink:
		safe_unlink_news(name)

	socketio.emit(
		'delete_comment',
		{"comment_id": comment_id, "article_id": article_id, "descendant_ids": descendant_ids},
        
		namespace='/news_comments'
	)
	return jsonify({"ok": True, "comment_id": comment_id})

def purge_reactions_for_article(article_id: int):
    ids = db.session.execute(sa.text(
        "SELECT id FROM news_comment WHERE article_id = :aid"
    ), {"aid": article_id}).scalars().all()
    purge_reactions_for_comments(ids, "news")

@app.route('/delete_article/<int:article_id>', methods=['POST'])
def delete_article(article_id):
     
	if 'user_id' not in session:
		flash('Access denied.')
		return redirect(url_for('news'))

	article = NewsArticle.query.get_or_404(article_id)
	user = User.query.get(session['user_id'])
	if not (user.is_admin or article.user_id == user.id):
		flash('Access denied.')
		return redirect(url_for('news'))

	try:
		purge_reactions_for_article(article.id)  # must NOT commit/begin inside
		db.session.delete(article)
		db.session.commit()
		flash('Article deleted.')
	except Exception:
		db.session.rollback()
		app.logger.exception('Delete failed for article %s', article_id)
		flash('Delete failed.', 'error')

	return redirect(url_for('news'))

@app.route('/logout')
def logout():
    session.clear()
    flash('Logged out.')
    return redirect(url_for('news'))

@app.route('/admin_delete_user/<int:user_id>', methods=['POST'])
@login_required
def admin_delete_user(user_id):
    if not current_user.is_admin:
        abort(403)

    user = User.query.get_or_404(user_id)

    if user.id == current_user.id:
        flash("You can't delete your own account from the admin panel.", "error")
        return redirect(url_for('admin_tools'))

    db.session.delete(user)
    db.session.commit()
    flash(f"User '{user.username}' has been deleted.", "success")
    return redirect(url_for('admin_tools'))

@app.route('/emojis/<filename>')
def emoji(filename):
    return send_from_directory('/mnt/storage/emojis', filename)

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form['email']
        password = request.form['password']
        user = User.query.filter_by(email=email).first()

        if user and user.check_password(password):
            if not user.email_verified:
                flash('Please verify your email before logging in.', 'warning')
                return redirect(url_for('login'))
            session.permanent = True
            login_user(user)
            session['user_id'] = user.id

            return redirect(url_for('home'))

        flash('Invalid email or password')

        if user:
            print("Entered password (raw):", password)
            print("Stored hash:", user.password_hash)
        else:
            print("No user found for email:", email)

        return redirect(url_for('login'))

    return render_template('login.html')

@app.route('/guest-login-273269803')
def guest_login():
	# define your existing guest credentials
	guest_email = os.getenv('GUEST_EMAIL')
	guest_password = os.getenv('GUEST_PASSWORD')

	# look up the guest user
	user = User.query.filter_by(email=guest_email).first()

	if not user:
		flash('Guest account not found.', 'danger')
		return redirect(url_for('login'))

	# double-check the password (optional)
	if not user.check_password(guest_password):
		flash('Guest password invalid.', 'danger')
		return redirect(url_for('login'))

	# log in the guest
	session.permanent = True
	login_user(user)
	session['user_id'] = user.id

	flash('Logged in as SDN guest. Welcome to Social Democracy Network', 'info')

	# send them straight to chat or home
	return redirect(url_for('home'))

@app.route('/reset_password/<token>', methods=['GET', 'POST'])
def reset_password_token(token):
    try:
        email = serializer.loads(token, salt='password-reset-salt', max_age=3600)
    except Exception:
        flash("The reset link is invalid or has expired.")
        return redirect(url_for('login'))

    if request.method == 'POST':
        user = User.query.filter_by(email=email).first_or_404()
        new_password = request.form['password']
        confirm_password = request.form['confirm_password']

        if new_password != confirm_password:
            flash('Passwords do not match.', 'danger')
            return redirect(url_for('register'))

        # Basic password rules
        if len(new_password) < 8 or not re.search(r'[A-Za-z]', new_password) or not re.search(r'\d', new_password):
            flash('Password must be at least 8 characters long and contain both letters and numbers.', 'danger')
            return redirect(url_for('register'))
        
        user.set_password(new_password)
        db.session.commit()
        flash("Your password has been successfully reset.")
        return redirect(url_for('login'))

    return render_template(
        'change_password.html',
        show_reset_form=True,
        reset_token=token
    )

@app.route('/admin/reset_password/<int:user_id>', methods=['POST'])
@login_required
def reset_password_admin(user_id):
    if not current_user.is_admin:
        flash("Access denied.")
        return redirect(url_for('home'))

    user = User.query.get_or_404(user_id)
    new_password = request.form['new_password']
    user.set_password(new_password)
    db.session.commit()
    flash(f"Password reset for user {user.username}")
    return redirect(url_for('admin_tools'))

@app.route('/admin/update_displayname/<int:user_id>', methods=['POST'])
@login_required
def update_displayname_admin(user_id):
    if not current_user.is_admin:
        flash("Access denied.")
        return redirect(url_for('home'))
    
    user = User.query.get_or_404(user_id)
    new_displayname = request.form['new_displayname']

    user.display_name = new_displayname
    db.session.commit()

    flash(f"Display name changed to {new_displayname} for user {user.username}")
    return redirect(url_for('admin_tools'))

@app.route("/admin/toggle-lock/<int:user_id>", methods=["POST"])
@login_required
def toggle_lock(user_id):
    if not current_user.is_admin:
        flash("Access denied.")
        return redirect(url_for('home'))
    user = User.query.get_or_404(user_id)
    user.locked = not user.locked
    db.session.commit()
    flash(f"User {'locked' if user.locked else 'unlocked'}.", "info")
    return redirect(url_for('admin_tools')) 

@app.route('/forgot_password', methods=['POST'])
def forgot_password():
    email = request.form['email']
    user = User.query.filter_by(email=email).first()
    if user:
        token = serializer.dumps(user.email, salt='password-reset-salt')

        reset_url = url_for('reset_password_token', token=token, _external=True)

        if not app.debug and '127.0.0.1' in reset_url:
            reset_url = reset_url.replace('127.0.0.1:5000', 'social-democracy.net')

        msg = flask_message(
            "Reset Your Password for Social Democracy Network",
            recipients=[user.email],
            body=f"Click the link below to reset your password:\n\n{reset_url}"
        )

        mail.send(msg)

        flash("A reset link has been sent to your email.")
    else:
        flash("If the email exists, a reset link will be sent.")
    return redirect(url_for('login'))

@app.route("/chat/get_messages", methods=["GET"])
@login_required
def get_messages():
    limit = int(request.args.get("limit", 10))
    before_id = request.args.get("before_id", type=int)
    prepend = request.args.get("prepend", "false") == "true"

    query = ChatMessage.query.order_by(ChatMessage.id.desc())

    if before_id:
        query = query.filter(ChatMessage.id < before_id)

    messages = query.limit(limit).all()
    if not prepend:
        messages.reverse()  # So they appear oldest → newest

    result = []
    for msg in messages:
        result.append({
            "user_id": msg.user.id,
            "id": msg.id,
            "username": msg.user.username,
            "display_name": msg.user.display_name,
            "avatar": msg.user.avatar_filename,
            "bio": msg.user.bio,
            "content": msg.content,
            "timestamp": msg.timestamp.isoformat(),
            "edited": msg.edited,
            "file_url": msg.file_url,
            "file_name": msg.file_name,
            "message_type": msg.message_type,
        })

    return jsonify(result)

@app.route("/chat/send", methods=["POST"])
@login_required
def send_chat_message():
	data = request.get_json()
	content = data.get("content", "").strip()
	file_url = data.get("file_url")
	file_name = data.get("file_name")
	message_type = data.get("message_type", "text")

	raw_content = data.get("content", "").strip()
	content = sanitize_comment_html(raw_content)

	if not content and not file_url:
		return jsonify({"error": "Empty message"}), 400

	print("/chat/send Raw content:", raw_content)
	print("/chat/send Sanitized content before saving:", content)

	message = ChatMessage(
		user_id=current_user.id,
		content=content,
		file_url=file_url,
		file_name=file_name,
		message_type=message_type,
		timestamp=datetime.now(timezone.utc)
	)
	
	print("/chat/send formatted content:", message.formatted_content())

	db.session.add(message)
	db.session.commit()

	socketio.emit("new_message", {
		"user_id": current_user.id,
		"username": current_user.username,
		"display_name": current_user.display_name,
		"avatar": current_user.avatar_filename or "",
		"bio": current_user.bio or "No bio available",
		"id": message.id,
		"content": message.formatted_content(),
		"timestamp": message.timestamp.isoformat(),
		"edited": message.edited,
		"file_url": message.file_url,
		"file_name": message.file_name,
		"message_type": message.message_type,
		"room_id": "chat_global",
	}, room="chat_global", namespace="/chat")

	return jsonify({
		"success": True,
		"message": {
			"user_id": current_user.id,
			"username": current_user.username,
			"display_name": current_user.display_name,
			"avatar": current_user.avatar_filename or "",
			"bio": current_user.bio or "No bio available",
			"id": message.id,
			"content": message.formatted_content(),
			"timestamp": message.timestamp.isoformat(),
			"file_url": message.file_url,
			"file_name": message.file_name,
			"message_type": message.message_type,
		}
})

_X_HOST_RE = re.compile(
	r'^(?:(?:www\.|mobile\.)?(?:x|twitter)\.com'
	r'|(?:www\.)?(?:fx|vx)?twitter\.com'
	r'|(?:www\.)?fixupx\.com'
	r'|(?:[\w-]+\.)?nitter\.[\w.-]+'
	r')$',
	re.I
)

# /<user>/status/<id>  OR  /i/status/<id>  OR  /i/web/status/<id>
_X_STATUS_USER_RE = re.compile(r'^/([A-Za-z0-9_\.]+)/status/(\d+)(?:/.*)?$')
_X_STATUS_I_RE    = re.compile(r'^/i(?:/web)?/status/(\d+)(?:/.*)?$')

# return (canonical_url, tweet_id)
def _normalize_x_url(url: str) -> tuple[str | None, str | None]:
	u = urlparse(url)
	host = u.netloc.split(':')[0].lower()
	if not _X_HOST_RE.match(host):
		return None, None
	path = u.path.rstrip('/')

	m = _X_STATUS_USER_RE.match(path)
	if m:
		user, tid = m.group(1), m.group(2)
		return f'https://x.com/{user}/status/{tid}', tid

	m = _X_STATUS_I_RE.match(path)
	if m:
		tid = m.group(1)
		return f'https://x.com/i/status/{tid}', tid

	return None, None

# optional www./staging., optional fx/vx prefix, then bsky + optional suffix, .app
_BSKY_HOST_RE = re.compile(
	r'^(?:(?:www\.|staging\.)?(?:fx|vx)?bsky[a-z0-9-]*\.app)$',
	re.I
)
# be a touch more permissive with rkey chars just in case
_BSKY_POST_RE = re.compile(r'^/profile/[^/]+/post/[A-Za-z0-9._-]+/?$')
_SCRIPT_TAG_RE = re.compile(r'<script\b[^<]*(?:(?!</script>)<[^<]*)*</script>', re.I)

def _normalize_bsky_url(url: str) -> str | None:
	u = urlparse(url)
	host = u.netloc.split(':')[0].lower()
	if not _BSKY_HOST_RE.match(host):
		return None

	path = u.path.rstrip('/')
	if not _BSKY_POST_RE.match(path):
		return None

	return f'https://bsky.app{path}'


def _oembed_x(url: str) -> dict | None:
	try:
		r = requests.get(
			'https://publish.twitter.com/oembed',
			params={'url': url, 'omit_script': '1', 'dnt': 'true', 'theme': 'dark'},
			timeout=8
		)
		r.raise_for_status()
		return {'type': 'x', 'url': url, 'embed_html': r.json().get('html', '')}
	except Exception:
		return None

_BSKY_ATURI_RE = re.compile(r'data-bluesky-uri="([^"]+)"')

def _oembed_bsky(url: str) -> dict | None:
    try:
        r = requests.get('https://embed.bsky.app/oembed',
                         params={'url': url, 'maxwidth': '600'}, timeout=8)
        r.raise_for_status()
        html = _SCRIPT_TAG_RE.sub('', r.json().get('html', ''))
        m = _BSKY_ATURI_RE.search(html)
        aturi = m.group(1) if m else None
        return {
            'type': 'bluesky',
            'url': url,
            'embed_html': html,   # keep as fallback
            'bsky_uri': aturi     # <-- add this
        }
    except Exception:
        return None
    
def normalize_article_url(raw):
    raw = (raw or "").strip()
    if not raw:
        return ""

    parsed = urlparse(raw)

    scheme = 'https'
    path = parsed.path   # <-- no rstrip('/')

    return urlunparse((
        scheme,
        parsed.netloc.lower(),
        path,
        '',
        parsed.query,
        ''
    ))

@app.route("/api/url-preview")
def url_preview():
	raw_url = (request.args.get("url") or "").strip()
	data_type = None
	if not raw_url:
		return jsonify({"error": "No URL"}), 400

	url = normalize_article_url(raw_url)

	if not url:
		return jsonify({"error": "No URL"}), 400
            
	# if "youtube.com" in url or "youtu.be" in url:
	# 	if data:
	# 		data['type'] = 'youtube'
	# 	article = NewsArticle.query.filter_by(url=url).first()
	# 	if not article:
	# 		return jsonify({"error": "Not found"}), 404
        
		# data = try_youtube_scrape(url)
		# if data:
		# 	data['type'] = 'youtube'   # <- add
		# 	data['url'] = url          # <- add (try_youtube_scrape didn’t include it)
		# 	return jsonify(data)
	
	# X / Twitter (incl. alt domains)
	x_url, x_id = _normalize_x_url(url)
	if x_url:
		try:
			data = _oembed_x(x_url)
			if data:
				data['tweet_id'] = x_id
				return jsonify(data)
		except Exception:
			pass

	# Bluesky
	bsky_url = _normalize_bsky_url(url)
	if bsky_url:
		try:
			return jsonify(_oembed_bsky(bsky_url))
		except Exception:
			pass
		
	article = NewsArticle.query.filter_by(url=url).first()
	video_id = None
	if not article:
		print("URL preview: article not found for URL:", repr(url))

		similar = (NewsArticle.query
			.filter(NewsArticle.url.ilike(f"%{url[:80]}%"))
			.limit(5)
			.all())
		print("Similar URLs in DB:")
		for a in similar:
			print("  ->", repr(a.url))    
		
		return jsonify({"error": "Not found"}), 404
	if article:
		if "youtube.com" in url or "youtu.be" in url:
			data_type =  'youtube'
			video_id = extract_youtube_video_id(url)

	return jsonify({
        "id": article.id,
		"url": article.url,
		"title": article.title,
		"description": article.description,
		"image_url": article.image_url,
		"authors": article.authors,
		"published": article.published,
		"source": article.source,
		"category": article.category,
        "type": data_type or "card",
        "embed_html": f'''
            <div class='responsive-youtube'>
                <iframe
                    src='https://www.youtube.com/embed/{video_id}?enablejsapi=1'
                    frameborder='0'
                    loading='lazy'
                    allowfullscreen>
                </iframe>
            </div>
            ''' if video_id is not None else ''
    })

def extract_youtube_video_id(url):
    parsed = urlparse(url)
    if "youtu.be" in parsed.netloc:
        return parsed.path.lstrip("/")
    if "youtube.com" in parsed.netloc:
        qs = dict(part.split('=') for part in parsed.query.split('&') if '=' in part)
        return qs.get("v")
    return None

@app.route("/chat/upload_chat_image", methods=["POST"])
@login_required
def upload_chat_image():
    MAX_FILE_SIZE = 16 * 1024 * 1024
    if request.content_length is not None and request.content_length > MAX_FILE_SIZE:
        return jsonify({"success": False, "error": "File too large (max 16 MB)"}), 400

    if "file" not in request.files:
        return jsonify({"success": False, "error": "No file provided"}), 400

    file = request.files["file"]

    if file.filename == "":
        return jsonify({"success": False, "error": "Empty filename"}), 400

    if not file.mimetype.startswith("image/"):
        return jsonify({"success": False, "error": "Invalid file type"}), 400

    # Ensure unique name: chatimg0001.jpg, etc.
    ext = os.path.splitext(file.filename)[1]
    prefix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=5))
    base = f"{prefix}_chatimg"
    i = 1
    while True:
        filename = f"{base}{i:03}{ext}"
        path = get_media_path("chat", filename)
        if not os.path.exists(path):
            break
        i += 1

    file.save(path)
    file_url = url_for("media", filename=f"chat/{filename}", _external=True)

    return jsonify({"success": True, "url": file_url, "filename": filename})

@app.route("/news/upload_news_image", methods=["POST"])
@login_required
def upload_news_image():
    print("***UPLOAD ROUTE HIT***")
    MAX_FILE_SIZE = 16 * 1024 * 1024
    if request.content_length is not None and request.content_length > MAX_FILE_SIZE:
        return jsonify({"success": False, "error": "File too large (max 16 MB)"}), 400

    if "file" not in request.files:
        return jsonify({"success": False, "error": "No file provided"}), 400

    file = request.files["file"]

    if file.filename == "":
        return jsonify({"success": False, "error": "Empty filename"}), 400

    if not file.mimetype.startswith("image/"):
        return jsonify({"success": False, "error": "Invalid file type"}), 400

    # Ensure unique name: newsimg0001.jpg, etc.
    ext = os.path.splitext(file.filename)[1]
    prefix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=5))
    base = f"{prefix}_newsimg"
    i = 1
    while True:
        filename = f"{base}{i:03}{ext}"
        path = get_media_path("news", filename)
        if not os.path.exists(path):
            break
        i += 1

    file.save(path)
    file_url = url_for("media", filename=f"news/{filename}")

    return jsonify({"success": True, "url": file_url, "filename": filename})

@app.route("/chat/delete_message/<int:message_id>", methods=["DELETE"])
@login_required
def delete_message(message_id):
    message = ChatMessage.query.get_or_404(message_id)
    if message.user_id != current_user.id and not current_user.is_admin:
        return jsonify({"error": "Unauthorized"}), 403
    
    # Delete attached images in /media/chat/ if they exist
    if message.content:  # assuming .content holds the HTML
        soup = BeautifulSoup(message.content, "html.parser")
        for img in soup.find_all("img"):
            src = img.get("src")
            if src and "/media/chat/" in src:
                filename = os.path.basename(src)
                file_path = os.path.join("mnt", "storage", "chat", filename)
                try:
                    os.remove(file_path)
                    print(f"Deleted image file: {file_path}")
                except FileNotFoundError:
                    print(f"File not found (already deleted?): {file_path}")
                except Exception as e:
                    print(f"Error deleting {file_path}: {e}")

    db.session.delete(message)
    db.session.commit() 
    socketio.emit('delete_message', {'message_id': message.id}, to='chat_global', namespace='/chat')
    return jsonify({"success": True})


logging.basicConfig(
    level=logging.DEBUG,
    format='[%(levelname)s] %(message)s'
)

@app.errorhandler(RequestEntityTooLarge)
def handle_large_file_error(e):
    return jsonify(success=False, error="File too large (server limit exceeded)"), 413

@app.context_processor
def inject_user():
    if hasattr(current_user, 'is_authenticated') and current_user.is_authenticated:
        user = User.query.get(current_user.get_id())
        return dict(current_user_obj=user)
    return dict(current_user_obj=None)

@app.context_processor
def inject_timezone():
    return {'timezone': timezone}

@app.template_filter("emojify")
def emojify(content):
    def replace(match):
        name = match.group(1)
        # Try each extension
        for ext in ['.png', '.gif', '.webp']:
            path = os.path.join('mnt/storage/emojis', name + ext)
            if os.path.exists(path):
                return f'<img src="media/emojis/{name}{ext}" alt="{name}" class="inline-emoji">'
        return match.group(0)  # fallback, keep text if not found

    return Markup(re.sub(r":([a-zA-Z0-9_]+):", replace, content))

@app.after_request
def add_csrf_cookie(response):
    response.set_cookie('csrf_token', generate_csrf())
    return response

# -------- News comments namespace --------
@socketio.on('connect', namespace='/news_comments')
def news_comments_connect():
    print('Client connected to /news_comments')

@socketio.on('disconnect', namespace='/news_comments')
def news_comments_disconnect():
    print('Client disconnected from /news_comments')

@socketio.on('join', namespace='/news_comments')
def handle_join_news_comments(room_id):
    join_room(room_id)
    print(f"🗞️ [news_comments] Joined room: {room_id}")

# -------- Messages namespace --------
@socketio.on('join', namespace='/messages')
def handle_join_messages(room_id):
    join_room(room_id)
    print(f"📥 [messages] Joined room: {room_id}")

@socketio.on('new_message', namespace='/messages')
def handle_new_message_messages(data):
    print("🔥 [messages] Rebroadcasting:", data)
    emit('new_message', data, room=data['room_id'], include_self=False)

# -------- Reactions namespace --------
@socketio.on('join', namespace='/reactions')
def handle_join_reactions(room_id):
    join_room(room_id)
    print(f"😮 [reactions] Joined room: {room_id}")

@socketio.on('reaction_update', namespace='/reactions')
def handle_reaction_update(data):
    print("🔥 [reactions] Rebroadcasting:", data)
    emit('reaction_update', data, room=data['room_id'])

# -------- Chat  namespace --------
@socketio.on('join', namespace='/chat')
def handle_join_chat(room_id):
    join_room(room_id)
    print(f"💬 [chat] Joined room: {room_id}")

@socketio.on('new_message', namespace='/chat')
def handle_new_message_chat(data):
    print("🔥 [chat] Rebroadcasting:", data)
    emit('new_message', data, room=data['room_id'])

# -------- Notifications  namespace --------
@socketio.on('connect', namespace='/notifications')
def notif_connect():
    print('🔔 /notifications client connected')

@socketio.on('join', namespace='/notifications')
def join_notifications(room_id):
    join_room(room_id)
    print(f"💬 [notifications] Joined room: {room_id}")

@socketio.on('new_notification', namespace='/notifications')
def new_notification(data):
    print("🔥 [notifications] Rebroadcasting:", data)
    emit('new_notification', data, room=data['room_id'])

if __name__ == '__main__':
    is_dev = os.environ.get("FLASK_ENV") == "development"
    socketio.run(app, debug=is_dev, use_reloader=is_dev)
