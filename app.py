import argparse
import errno
import hashlib
import html
import os
import secrets
import sqlite3
import webbrowser
from contextlib import closing
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from assessment import MAX_RETURN_RATE, assess_projects

ROOT = Path(__file__).resolve().parent
DB = ROOT / "event.sqlite3"
DEFAULT_BUDGET = 10_000_000


def load_env(path):
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        name, separator, value = line.partition("=")
        name = name.strip()
        if separator and name in {"OPENAI_API_KEY", "OPENAI_MODEL"}:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if value:
                os.environ.setdefault(name, value)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def esc(value):
    return html.escape(str(value), quote=True)


def money(value):
    return f"{value:,}원"


def card(title, body):
    return f'<section><h2>{title}</h2>{body}</section>'


def page(body, state=None):
    watch_script = """<script>setInterval(async () => {
        try {
            const response = await fetch('/state');
            if (response.ok && await response.text() !== document.body.dataset.state) location.replace('/');
        } catch {}
    }, 5000);</script>""" if state else ""
    return f'''<!doctype html><html lang="ko"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">{watch_script}
    <link rel="stylesheet" href="/style.css"><title>링크 | 동아리 모의투자</title></head>
    <body data-state="{esc(state or '')}"><header><img class="link-logo" src="/link-logo.png" alt="" width="496" height="456"><b>LINK</b><span>동아리 모의투자</span><button class="refresh" type="button" onclick="location.reload()">새로고침</button></header><main>{body}</main></body></html>'''


def initialize(db):
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS event(id INTEGER PRIMARY KEY CHECK(id=1),
            admin TEXT NOT NULL, phase TEXT NOT NULL, budget INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS club(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
            project TEXT NOT NULL, code TEXT UNIQUE NOT NULL);
        CREATE TABLE IF NOT EXISTS investment(ticket TEXT PRIMARY KEY, sender INTEGER NOT NULL,
            recipient INTEGER NOT NULL, amount INTEGER NOT NULL CHECK(amount>0 AND sender<>recipient));
    """)
    db.execute('BEGIN IMMEDIATE')
    if 'round_id' not in {row[1] for row in db.execute('PRAGMA table_info(event)')}:
        db.execute('ALTER TABLE event ADD COLUMN round_id INTEGER NOT NULL DEFAULT 1')
    if 'rate' not in {row[1] for row in db.execute('PRAGMA table_info(club)')}:
        db.execute(f'ALTER TABLE club ADD COLUMN rate INTEGER CHECK(rate BETWEEN 1 AND {MAX_RETURN_RATE})')
    if 'introduction' not in {row[1] for row in db.execute('PRAGMA table_info(club)')}:
        db.execute("ALTER TABLE club ADD COLUMN introduction TEXT NOT NULL DEFAULT ''")
    club_schema = db.execute("SELECT sql FROM sqlite_master WHERE name='club'").fetchone()[0]
    if any(f'rate BETWEEN {minimum} AND 100)' in club_schema for minimum in (0, 1)):
        # SQLite requires rebuilding the table to change a CHECK constraint.
        db.execute(f"""
            CREATE TABLE club_new(
                id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
                project TEXT NOT NULL, code TEXT UNIQUE NOT NULL,
                rate INTEGER CHECK(rate BETWEEN 0 AND {MAX_RETURN_RATE}),
                introduction TEXT NOT NULL DEFAULT ''
            )
        """)
        db.execute("""
            INSERT INTO club_new(id,name,project,code,rate,introduction)
            SELECT id,name,project,code,rate,introduction FROM club
        """)
        db.execute('DROP TABLE club')
        db.execute('ALTER TABLE club_new RENAME TO club')
    db.commit()
    if not db.execute("SELECT 1 FROM event").fetchone():
        admin = secrets.token_urlsafe(15)
        db.execute("INSERT INTO event(id,admin,phase,budget) VALUES(1,?,'setup',?)", (admin, DEFAULT_BUDGET))
        db.commit()


def round_field(round_id):
    return f'<input type="hidden" name="round" value="{round_id}">'


def restart_form(round_id):
    fields = round_field(round_id) + (
        '<label><input type="checkbox" name="confirm" value="yes" required> '
        '모든 동아리의 소개, 수익률, 투자 내역을 초기화하고 같은 초기 자금으로 다시 시작합니다.</label>'
    )
    return card('새 라운드', form('restart', fields, '행사 다시 시작하기'))


def form(action, fields, button):
    return f'<form action="/{action}" method="post">{fields}<button>{button}</button></form>'


def entry_form():
    fields = '<label>입장 코드<input type="password" name="code" placeholder="동아리 또는 관리자 코드" autocomplete="off" spellcheck="false" required></label>'
    return form('login', fields, '입장하기')


# 원 미만 수익은 전체 포트폴리오를 합산한 뒤 한 번만 버린다.
PORTFOLIO = """
    SELECT sender, SUM(amount) AS principal, SUM(amount * club.rate) / 100 AS profit
    FROM investment JOIN club ON club.id = investment.recipient GROUP BY sender
"""


CLUB_ACCOUNTS = f"""
    WITH portfolio AS ({PORTFOLIO}),
         funding AS (
             SELECT recipient, SUM(amount) AS received
             FROM investment GROUP BY recipient
         )
    SELECT club.id, club.name,
           event.budget + coalesce(funding.received, 0) - coalesce(portfolio.principal, 0) AS assets,
           coalesce(portfolio.profit, 0) AS profit,
           coalesce(funding.received, 0) AS received,
           coalesce(portfolio.principal, 0) AS principal
    FROM club CROSS JOIN event
    LEFT JOIN funding ON funding.recipient = club.id
    LEFT JOIN portfolio ON portfolio.sender = club.id
"""


def club_scores(db):
    return db.execute(f"SELECT name, assets, principal, profit FROM ({CLUB_ACCOUNTS}) ORDER BY name").fetchall()


def ranking_list(rows, final=False):
    rows = sorted(rows, key=lambda row: row[1], reverse=True)
    body = ''
    previous = None
    for index, (name, total) in enumerate(rows, 1):
        if total != previous:
            rank = index
        if final and rank > 3:
            break
        body += f'<li><strong>{rank}위</strong><span>{esc(name)}</span><b>{money(total)}</b></li>'
        previous = total
    if not body:
        return '<p>참여 동아리가 없습니다.</p>'
    return f'<ol>{body}</ol>'


def combined_ranking(scores, final=False):
    totals = [(name, assets + principal + profit) for name, assets, principal, profit in scores]
    return ranking_list(totals, final=final)


def results(db):
    return '<small>행사 종료</small><h1>최종 합산 순위</h1>' + combined_ranking(club_scores(db), final=True)


def received_history(db, recipient):
    investors = db.execute("""
        SELECT club.name, SUM(investment.amount), COUNT(*)
        FROM investment JOIN club ON club.id = investment.sender
        WHERE investment.recipient = ?
        GROUP BY club.id ORDER BY club.name
    """, (recipient,))
    entries = ''.join(
        f'<article><h3>{esc(name)}</h3><p>총 {money(total)} · {count}회 투자</p></article>'
        for name, total, count in investors
    )
    return card('받은 투자 내역', entries or '<p>아직 받은 투자가 없습니다.</p>')


def welcome_screen(budget):
    return f'''
        <section class="welcome">
            <h1><img class="link-logo" src="/link-logo.png" alt="" width="496" height="456"><span>LINK Demo Day</span></h1>
            <p class="welcome-subtitle">동아리 모의투자</p>
            <details class="welcome-guide">
                <summary>행사 안내문</summary>
                <ol>
                    <li>처음 참가하는 팀은 동아리 이름과 프로젝트 소개를 입력하고 입장 코드를 직접 정하세요. 이미 가입했다면 입장 코드를 입력하세요.</li>
                    <li>팀마다 초기 투자금 {money(budget)}이 주어집니다. 투자할 동아리와 금액을 선택해 투자를 진행하세요.</li>
                    <li>행사가 끝나면 남은 잔액, 보낸 투자 원금, 투자 순이익을 더해 최종 순위를 정합니다.</li>
                </ol>
            </details>
            <a class="welcome-start" href="/login">모의투자 시작하기</a>
        </section>
    '''


def entry_screen(phase, round_id):
    body = '<h1>모의투자 입장</h1>' + card('입장 코드', entry_form())
    if phase == 'live':
        body += introduction_form('', round_id, signup=True)
    return body


def introduction_form(name, round_id, draft='', signup=False):
    fields = round_field(round_id)
    if signup:
        fields += (
            '<label>동아리 이름<input name="name" maxlength="80" required '
            f'value="{esc(name)}"></label>'
            '<label>입장 코드 (직접 정하는 코드)<input type="password" name="code" maxlength="80" '
            'autocomplete="new-password" required></label>'
        )
    fields += (
        '<label>우리 동아리 프로젝트 소개<textarea name="introduction" rows="6" maxlength="3000" required '
        'placeholder="동아리와 메인 프로젝트를 소개해 주세요.">'
        f'{esc(draft)}</textarea></label><p>등록한 소개는 이후에도 같은 코드로 사용합니다.</p>'
    )
    fields += '<p>작성한 소개를 OpenAI로 보내 문제 인식, 아이템의 적합성, 시장 조사, 차별성, 실현 가능성을 평가합니다. 이미 구현한 기능이 있으면 소개에 적어 주세요.</p>'
    if signup:
        return card('동아리 회원가입', form('signup', fields, '가입하고 입장'))
    return f'<h1>{esc(name)}</h1>' + card('첫 입장', form('introduce', fields, '소개 등록하고 입장'))


def check_signup_availability(db, name, code, admin):
    if db.execute('SELECT 1 FROM club WHERE name=? COLLATE NOCASE', (name,)).fetchone():
        raise ValueError('이미 등록된 동아리 이름입니다. 입장 코드를 사용해 주세요.')
    if secrets.compare_digest(digest(code), digest(admin)) or db.execute(
        'SELECT 1 FROM club WHERE code=?', (code,)
    ).fetchone():
        raise ValueError('다른 입장 코드를 입력해 주세요.')


def dashboard(db, club, budget, round_id):
    cid, name, introduction, code = club
    assets, received, principal = db.execute(
        f"SELECT assets, received, principal FROM ({CLUB_ACCOUNTS}) WHERE id=?", (cid,)
    ).fetchone()
    items = db.execute("SELECT id,name FROM club WHERE id<>? AND introduction<>'' ORDER BY name", (cid,)).fetchall()
    choices = ''.join(f'<option value="{i}">{esc(n)}</option>' for i, n in items)
    fields = round_field(round_id) + f'''<input type="hidden" name="ticket" value="{secrets.token_hex(16)}">
        <label>투자할 동아리<select name="recipient" required><option value="">동아리 선택</option>{choices}</select></label>
        <label>투자 금액 (원)<input type="number" inputmode="numeric" name="amount" min="1" max="{assets}" list="amounts" required></label>
        <datalist id="amounts">{''.join(f'<option value="{n}">' for n in (100,1000,5000,10000,50000) if n <= assets)}</datalist>'''
    invest_form = form('invest', fields, '투자하기') if assets > 0 else '투자할 수 있는 잔액이 없습니다.'
    if not items:
        invest_form = '다른 동아리가 소개를 등록하면 투자할 수 있습니다.'
    return f'''<small>투자 진행 중</small><h1>{esc(name)}</h1>
        <section><h2>우리 동아리 프로젝트 소개</h2><p>{esc(introduction)}</p>
        <details><summary>입장 비번</summary><p><code>{esc(code)}</code></p></details></section>
        <div class="metrics"><div><span>투자 가능 잔액</span><strong>{money(assets)}</strong></div>
        <div><span>받은 투자금</span><strong>{money(received)}</strong></div></div>
        <section><h2>내 투자 현황</h2>
        <p>초기 자금 {money(budget)}</p>
        <p>보낸 투자금 {money(principal)}</p>
        <p>투자하면 잔액이 줄어듭니다. 최종 순위에는 잔액, 보낸 투자 원금, 투자 순이익이 모두 반영됩니다.</p>
        </section>''' + received_history(db, cid) + card('모의투자', invest_form)


def admin_screen(db, phase, round_id):
    if phase == 'setup':
        return card('행사 준비', form('start', f'''<label>동아리당 투자금 (원)<input name="budget" type="number" min="1" max="1000000000" value="{DEFAULT_BUDGET}" required></label>
            <p>행사를 시작하면 각 동아리가 이름과 프로젝트 소개를 입력해 가입할 수 있습니다.</p>''', '행사 시작'))
    scores = club_scores(db)
    standings = card('최종 순위 미리보기', '<p>현재 자산에 투자 원금과 순이익을 더한 순위입니다.</p>' + combined_ranking(scores))
    standings += card('자산 순위', ranking_list([(name, assets) for name, assets, _, _ in scores]))
    standings += card('투자 이익 순위', ranking_list([(name, profit) for name, _, _, profit in scores]))
    return standings + card('동아리로 입장', entry_form()) + card('행사 종료', form('finish', round_field(round_id) + '<label><input type="checkbox" required name="confirm" value="yes"> 투자를 마감하고 최종 순위를 공개합니다.</label>', '종료 및 결과 공개'))


class EventServer(ThreadingHTTPServer):
    request_queue_size = 256


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body):
        data = body.encode()
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, path='/', cookie=None):
        self.send_response(303)
        if cookie is not None:
            self.send_header('Set-Cookie', f'session={cookie}; Path=/; HttpOnly; SameSite=Strict')
        self.send_header('Location', path)
        self.end_headers()

    def identity(self, db, admin):
        jar = SimpleCookie()
        jar.load(self.headers.get('Cookie', ''))
        key = jar['session'].value if 'session' in jar else ''
        is_admin = secrets.compare_digest(digest(key), digest(digest(admin)))
        club = next(((i,n,intro,c) for i,n,c,intro in db.execute('SELECT id,name,code,introduction FROM club')
                     if secrets.compare_digest(digest(key), digest(digest(c)))), None)
        return is_admin, club

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == '/welcome':
            with closing(sqlite3.connect(DB)) as db:
                budget = db.execute('SELECT budget FROM event').fetchone()[0]
            self.reply(200, page(welcome_screen(budget)))
            return
        if path == '/login':
            with closing(sqlite3.connect(DB)) as db:
                phase, round_id = db.execute('SELECT phase,round_id FROM event').fetchone()
            self.reply(200, page(entry_screen(phase, round_id)))
            return
        if path in ('/style.css', '/link-logo.png'):
            data = (ROOT / path[1:]).read_bytes()
            self.send_response(200)
            content_type = 'text/css; charset=utf-8' if path == '/style.css' else 'image/png'
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path in ('/phase', '/state'):
            with closing(sqlite3.connect(DB)) as db:
                phase, round_id = db.execute('SELECT phase,round_id FROM event').fetchone()
                self.reply(200, phase if path == '/phase' else f'{phase}-{round_id}')
            return
        if path != '/':
            self.send_error(404)
            return
        with closing(sqlite3.connect(DB)) as db:
            db.execute('BEGIN')
            admin, phase, budget, round_id = db.execute('SELECT admin,phase,budget,round_id FROM event').fetchone()
            manager, club = self.identity(db, admin)
            if phase == 'ended':
                body = results(db)
                if not manager:
                    body += '<details><summary>코드로 입장</summary>' + entry_form() + '</details>'
            elif manager:
                body = '<h1>행사 운영</h1>' + admin_screen(db, phase, round_id)
            elif club and not club[2]:
                body = introduction_form(club[1], round_id)
            elif club:
                body = dashboard(db, club, budget, round_id)
            else:
                body = welcome_screen(budget)
            if self.path == '/?invested' and club:
                body = '<p role="status">투자가 반영되었습니다.</p>' + body
            if manager and phase in ('live', 'ended'):
                ratings = []
                for club_id, name, project, introduction, rate, code in db.execute(
                    'SELECT id,name,project,introduction,rate,code FROM club ORDER BY name'
                ):
                    if not introduction:
                        status = '소개 등록 대기'
                    elif project != introduction or rate is None:
                        status = '평가 대기'
                    else:
                        status = f'{rate}%'
                    description = f'<p>{esc(introduction)}</p>' if introduction else ''
                    club_fields = round_field(round_id) + f'<input type="hidden" name="club_id" value="{club_id}">'
                    adjustment = ''
                    if phase == 'live' and introduction and project == introduction and rate is not None:
                        rate_fields = club_fields + (
                            f'<label>{esc(name)} 수익률 (%)<input name="rate" type="number" '
                            f'min="1" max="{MAX_RETURN_RATE}" step="1" value="{rate}" required></label>'
                        )
                        adjustment = form('update-rate', rate_fields, '수익률 저장')
                    reset_fields = club_fields + (
                        '<label><input type="checkbox" name="confirm" value="yes" required> '
                        f'{esc(name)}의 계정, 소개, 수익률을 삭제하고 주고받은 투자를 취소합니다.</label>'
                    )
                    reset = form('reset-club', reset_fields, '이 동아리 초기화 및 삭제')
                    ratings.append(
                        f'<article><h3>{esc(name)}</h3>{description}<p>입장 코드 <code>{esc(code)}</code></p>'
                        f'<strong>{status}</strong>{adjustment}{reset}</article>'
                    )
                body = card('동아리별 초기화 및 수익률', ''.join(ratings)) + body
                body += restart_form(round_id)
            if manager or club:
                body += form('logout', '', '로그아웃')
            self.reply(200, page(body, state=f'{phase}-{round_id}'))

    def do_POST(self):
        try:
            if self.headers.get('Sec-Fetch-Site') == 'cross-site':
                raise ValueError('다시 접속해 주세요.')
            size = int(self.headers.get('Content-Length', 0))
            if not 0 <= size <= 65536:
                raise ValueError('입력 크기를 확인하세요.')
            data = parse_qs(self.rfile.read(size).decode())
            def field(name):
                return data.get(name, [''])[0].strip()
            with closing(sqlite3.connect(DB, timeout=15)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                admin, phase, budget, round_id = db.execute('SELECT admin,phase,budget,round_id FROM event').fetchone()
                manager, club = self.identity(db, admin)
                if self.path == '/login':
                    code = field('code')
                    is_admin_code = secrets.compare_digest(digest(code), digest(admin))
                    if not is_admin_code and not db.execute('SELECT 1 FROM club WHERE code=?', (code,)).fetchone():
                        raise ValueError('입장 코드를 확인해 주세요.')
                    return self.redirect(cookie=digest(code))
                if self.path in ('/start', '/finish', '/restart', '/reset-club', '/update-rate') and not manager:
                    self.reply(403, page(card('권한 확인', '<p>관리자만 행사를 운영할 수 있습니다.</p><a href="/">돌아가기</a>')))
                    return
                if self.path in ('/restart', '/reset-club', '/finish', '/invest', '/introduce', '/signup', '/update-rate') and field('round') != str(round_id):
                    raise ValueError('라운드가 변경되었습니다. 현재 행사 화면에서 다시 시도하세요.')
                if self.path == '/logout':
                    return self.redirect(cookie='')
                if self.path == '/start' and manager and phase == 'setup':
                    budget = int(field('budget'))
                    if not 1 <= budget <= 10**9:
                        raise ValueError('동아리당 초기 자금을 확인해 주세요.')
                    db.execute("UPDATE event SET phase='live',budget=?", (budget,))
                elif phase == 'live' and (self.path == '/signup' or (self.path == '/introduce' and club)):
                    signup = self.path == '/signup'
                    if not signup and club[2]:
                        return self.redirect()
                    name = field('name') if signup else club[1]
                    intro = field('introduction')
                    if not 1 <= len(name) <= 80:
                        raise ValueError('동아리 이름을 1~80자로 입력해 주세요.')
                    if not 1 <= len(intro) <= 3000:
                        raise ValueError('소개를 1~3000자로 입력해 주세요.')
                    if signup:
                        code = field('code')
                        if not 1 <= len(code) <= 80:
                            raise ValueError('입장 코드를 1~80자로 입력해 주세요.')
                        check_signup_availability(db, name, code, admin)
                    db.rollback()
                    try:
                        rate = assess_projects([intro])[intro]
                    except ValueError as error:
                        draft = introduction_form(name, round_id, intro, signup=signup)
                        self.reply(400, page(f'<p>{esc(error)}</p>' + draft))
                        return
                    db.execute('BEGIN IMMEDIATE')
                    if db.execute('SELECT phase,round_id FROM event').fetchone() != ('live', round_id):
                        raise ValueError('행사 상태가 변경되었습니다. 현재 화면에서 다시 시도하세요.')
                    if signup:
                        check_signup_availability(db, name, code, admin)
                        db.execute('INSERT INTO club(name,project,code,rate,introduction) VALUES(?,?,?,?,?)',
                                   (name, intro, code, rate, intro))
                        db.commit()
                        return self.redirect(cookie=digest(code))
                    db.execute("UPDATE club SET project=?,rate=?,introduction=? WHERE id=? AND introduction=''",
                               (intro, rate, intro, club[0]))
                elif self.path == '/update-rate' and manager and phase == 'live':
                    rate = int(field('rate'))
                    if not 1 <= rate <= MAX_RETURN_RATE:
                        raise ValueError(f'수익률은 1~{MAX_RETURN_RATE}% 사이의 정수로 입력해 주세요.')
                    updated = db.execute("""
                        UPDATE club SET rate=?
                        WHERE id=? AND introduction<>'' AND project=introduction AND rate IS NOT NULL
                    """, (rate, int(field('club_id'))))
                    if updated.rowcount != 1:
                        raise ValueError('평가가 완료된 동아리를 선택해 주세요.')
                elif self.path == '/restart' and manager and phase in ('live', 'ended') and field('confirm') == 'yes':
                    db.execute('DELETE FROM investment')
                    db.execute("UPDATE club SET introduction='', project='', rate=NULL")
                    db.execute("UPDATE event SET phase='live', round_id=round_id+1")
                elif self.path == '/reset-club' and manager and phase in ('live', 'ended') and field('confirm') == 'yes':
                    target = int(field('club_id'))
                    db.execute('DELETE FROM investment WHERE sender=? OR recipient=?', (target, target))
                    deleted = db.execute('DELETE FROM club WHERE id=?', (target,))
                    if deleted.rowcount != 1:
                        raise ValueError('삭제할 동아리를 확인해 주세요.')
                    db.execute('UPDATE event SET round_id=round_id+1 WHERE id=1')
                elif self.path == '/finish' and manager and phase == 'live' and field('confirm') == 'yes':
                    db.execute("UPDATE event SET phase='ended'")
                elif self.path == '/invest' and club and club[2] and phase == 'live':
                    sender = club[0]
                    recipient, amount = int(field('recipient')), int(field('amount'))
                    ticket = field('ticket')
                    if not ticket or len(ticket) > 64 or recipient == sender or not db.execute("SELECT 1 FROM club WHERE id=? AND introduction<>''", (recipient,)).fetchone():
                        raise ValueError('투자할 다른 동아리를 선택하세요.')
                    prior = db.execute('SELECT sender,recipient,amount FROM investment WHERE ticket=?', (ticket,)).fetchone()
                    if prior is None:
                        assets = db.execute(
                            f"SELECT assets FROM ({CLUB_ACCOUNTS}) WHERE id=?", (sender,)
                        ).fetchone()[0]
                        if not 0 < amount <= assets:
                            raise ValueError('남은 투자금 범위에서 금액을 입력하세요.')
                        db.execute('INSERT INTO investment VALUES(?,?,?,?)', (ticket,sender,recipient,amount))
                    elif prior != (sender, recipient, amount):
                        raise ValueError('화면을 새로 열고 투자해 주세요.')
                else:
                    raise ValueError('현재 진행할 수 없습니다. 행사 상태를 확인해 주세요.')
                db.commit()
                self.redirect('/?invested' if self.path == '/invest' else '/')
        except (ValueError, OverflowError, sqlite3.IntegrityError) as error:
            message = str(error) if type(error) is ValueError and not str(error).startswith('invalid literal') else '입력한 값과 동아리 이름 중복 여부를 확인하세요.'
            self.reply(400, page(card('입력 확인', f'<p>{esc(message)}</p><a href="/login">입장 화면으로</a>')))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, help='기본 포트는 8000이며 사용 중이면 빈 포트를 선택합니다.')
    parser.add_argument('--open-browser', action=argparse.BooleanOptionalAction, default=True)
    args = parser.parse_args()
    load_env(ROOT / ".env")
    os.umask(0o077)
    with closing(sqlite3.connect(DB)) as db:
        initialize(db)
        print('운영자 입장 코드:', db.execute('SELECT admin FROM event').fetchone()[0], flush=True)
    port = 8000 if args.port is None else args.port
    try:
        server = EventServer((args.host, port), Handler)
    except OSError as error:
        if args.port is not None or error.errno != errno.EADDRINUSE:
            raise
        server = EventServer((args.host, 0), Handler)
    with server:
        local_host = 'localhost' if args.host == '0.0.0.0' else args.host
        url = f'http://{local_host}:{server.server_port}'
        print(f'서버 시작: {url}', flush=True)
        if args.open_browser:
            webbrowser.open(f'{url}/welcome')
        server.serve_forever()
