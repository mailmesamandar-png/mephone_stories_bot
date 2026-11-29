"""Independent Telegram Stories worker. No channel posting or account login credentials."""
import os, json, time, sqlite3, logging, io, re
from pathlib import Path
import requests
from PIL import Image, ImageOps
from story_render import recognize, render, StoryInputError

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
LOG = logging.getLogger('mephone-stories')
TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')
OPERATORS = {int(x.strip()) for x in os.getenv('ALLOWED_USER_IDS', '').split(',') if x.strip()}
OWNERS = {int(x.strip()) for x in os.getenv('STORY_ACCOUNT_IDS', '').split(',') if x.strip()}
SOURCE_CHANNEL = int(os.getenv('SOURCE_CHANNEL_ID', '0'))
PERIOD = int(os.getenv('STORY_ACTIVE_PERIOD', '86400'))
INTERVAL = max(0, int(os.getenv('STORY_INTERVAL_SECONDS', '0')))
PATH = os.getenv('DATABASE_PATH', '/data/stories.sqlite3')
DB = None
START = 'Story joylashni boshlash'
STATUS = 'Storylar navbati'
STOP = 'Barcha jarayonlarni to‘xtatish'
KEYBOARD = {'keyboard': [[{'text': START}], [{'text': STATUS}], [{'text': STOP}]], 'resize_keyboard': True, 'is_persistent': True}

class ApiError(Exception):
    def __init__(self, code, retry_after=0, description=''):
        self.code, self.retry_after = code, retry_after
        self.description = str(description).replace(TOKEN, '[REDACTED]')[:240] if TOKEN else str(description)[:240]
        super().__init__(f'Telegram API error {code}')

def api(method, data=None, files=None):
    url = f'https://api.telegram.org/bot{TOKEN}/{method}'
    if files:
        response = requests.post(url, data=data or {}, files=files, timeout=(10, 60))
    else:
        response = requests.post(url, json=data or {}, timeout=(10, 40))
    try: result = response.json()
    except ValueError: raise ApiError(response.status_code) from None
    if not result.get('ok'):
        raise ApiError(result.get('error_code', response.status_code), result.get('parameters', {}).get('retry_after', 0), result.get('description',''))
    return result['result']

def notify(uid, message, keyboard=False):
    data = {'chat_id': uid, 'text': message}
    if keyboard: data['reply_markup'] = KEYBOARD
    try: api('sendMessage', data)
    except Exception as exc: LOG.warning('Notification error: %s', type(exc).__name__)

def init_db(path):
    global DB
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    DB = sqlite3.connect(path)
    DB.row_factory = sqlite3.Row
    DB.execute('PRAGMA journal_mode=WAL')
    DB.executescript('''
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, val TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS accounts(owner INTEGER PRIMARY KEY, connection TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, stories INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS photos(id INTEGER PRIMARY KEY, uploader INTEGER NOT NULL, message INTEGER NOT NULL, file TEXT NOT NULL, UNIQUE(uploader,message));
    CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, photo INTEGER NOT NULL, owner INTEGER NOT NULL, connection TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', due REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, story_id INTEGER, reason TEXT, UNIQUE(photo,owner));
    CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(state,due,id);
    ''')
    with DB:
        DB.execute("UPDATE jobs SET state='uncertain',reason='Interrupted during upload; not retried' WHERE state='sending'")

def register_connection(connection):
    owner = int(connection['user']['id'])
    if owner not in OWNERS: return
    cid = connection['id']
    enabled = int(bool(connection.get('is_enabled')))
    stories = int(bool((connection.get('rights') or {}).get('can_manage_stories')))
    old = DB.execute('SELECT connection FROM accounts WHERE owner=?',(owner,)).fetchone()
    if old and old['connection'] != cid and not enabled: return
    with DB:
        DB.execute('INSERT INTO accounts VALUES (?,?,?,?) ON CONFLICT(owner) DO UPDATE SET connection=excluded.connection,enabled=excluded.enabled,stories=excluded.stories',(owner,cid,enabled,stories))
        if not enabled or not stories:
            DB.execute("UPDATE jobs SET state='cancelled',reason='Account disconnected or permission revoked' WHERE owner=? AND state='pending'",(owner,))
        else:
            DB.execute("UPDATE jobs SET state='cancelled',reason='Connection replaced' WHERE owner=? AND connection<>? AND state='pending'",(owner,cid))
    LOG.info('Account connection updated: enabled=%s story permission=%s',enabled,stories)

def enqueue(uid, message, price=None):
    accounts = [a for a in DB.execute('SELECT owner,connection FROM accounts WHERE enabled=1 AND stories=1 ORDER BY owner') if a['owner'] in OWNERS]
    if not accounts:
        if uid>0: notify(uid,'Story joylash uchun ruxsat berilgan akkaunt ulanmagan.')
        LOG.info('No authorized story accounts available for incoming photo'); return 0
    with DB:
        cur = DB.execute('INSERT OR IGNORE INTO photos(uploader,message,file) VALUES (?,?,?)',(uid,message['message_id'],(message['photo'][-1] if message.get('photo') else message['document'])['file_id']))
        if cur.rowcount != 1: return 0
        photo_id=cur.lastrowid
        if price is not None: DB.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('price:'+str(photo_id),json.dumps(price)))
        DB.executemany('INSERT INTO jobs(photo,owner,connection) VALUES (?,?,?)',[(photo_id,a['owner'],a['connection']) for a in accounts])
    LOG.info('Photo queued: %s target account(s)',len(accounts))
    return len(accounts)

def prepare_photo(data):
    with Image.open(io.BytesIO(data)) as src:
        if src.width * src.height > 40_000_000: raise ValueError('Image too large')
        image = ImageOps.exif_transpose(src).convert('RGB')
        image = ImageOps.contain(image, (1080,1920), Image.Resampling.LANCZOS)
        canvas = Image.new('RGB',(1080,1920),(0,0,0))
        canvas.paste(image,((1080-image.width)//2,(1920-image.height)//2))
        output = io.BytesIO(); canvas.save(output,format='JPEG',quality=92,optimize=True)
        result = output.getvalue()
        if len(result)>10_000_000: raise ValueError('Story exceeds size limit')
        return result

def download(file_id):
    f = api('getFile',{'file_id':file_id})
    if f.get('file_size',0)>20_000_000: raise ValueError('File too large')
    r = requests.get(f'https://api.telegram.org/file/bot{TOKEN}/{f["file_path"]}',timeout=(10,30),stream=True)
    r.raise_for_status()
    data=bytearray()
    with r:
        for chunk in r.iter_content(65536):
            data.extend(chunk)
            if len(data)>20_000_000: raise ValueError('File too large')
    return bytes(data)

def set_state(job, state, reason=None, story_id=None):
    with DB: DB.execute('UPDATE jobs SET state=?,reason=?,story_id=? WHERE id=?',(state,reason,story_id,job))
    LOG.info('Story job %s: %s %s',job,state,reason or '')
    if state in ('failed','uncertain','cancelled') and reason:
        row=DB.execute('SELECT p.uploader FROM jobs j JOIN photos p ON p.id=j.photo WHERE j.id=?',(job,)).fetchone()
        if row and row['uploader']>0: notify(row['uploader'],f'Story joylanmadi: {reason}')
        elif row:
            for operator in OPERATORS: notify(operator,f'Kanaldagi story joylanmadi: {reason}')

def process_one():
    job = DB.execute("SELECT j.*,p.file FROM jobs j JOIN photos p ON p.id=j.photo WHERE j.state='pending' AND j.due<=? ORDER BY j.id LIMIT 1",(time.time(),)).fetchone()
    if not job: return False
    ident=job['id']; owner=job['owner']
    account=DB.execute('SELECT * FROM accounts WHERE owner=?',(owner,)).fetchone()
    if owner not in OWNERS or not account or not account['enabled'] or not account['stories'] or account['connection']!=job['connection']:
        set_state(ident,'cancelled','Account permission missing'); return True
    try:
        live=api('getBusinessConnection',{'business_connection_id':job['connection']})
        if int(live['user']['id'])!=owner or not live.get('is_enabled') or not (live.get('rights') or {}).get('can_manage_stories'):
            set_state(ident,'cancelled','Account permission revoked'); return True
        username=live['user'].get('username')
        if not username: raise StoryInputError('Akkauntning ochiq @username manzili yo‘q')
        image=download(job['file'])
        cache_key='price:'+str(job['photo'])
        cached=DB.execute('SELECT val FROM meta WHERE key=?',(cache_key,)).fetchone()
        row=json.loads(cached['val']) if cached else recognize(image)
        if not cached:
            with DB: DB.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',(cache_key,json.dumps(row)))
        video,area=render(image,row,username)
    except ApiError as e:
        if e.code==429 and job['attempts']<4:
            with DB: DB.execute('UPDATE jobs SET due=?,attempts=attempts+1 WHERE id=?',(time.time()+max(1,e.retry_after),ident))
        else: set_state(ident,'failed',f'Preparation API error {e.code}: {e.description}')
        return True
    except StoryInputError as e:
        set_state(ident,'failed',str(e)); return True
    except Exception as e:
        set_state(ident,'failed',f'Photo preparation: {type(e).__name__}'); return True
    with DB:
        DB.execute("UPDATE jobs SET state='sending',attempts=attempts+1 WHERE id=? AND state='pending'",(ident,))
    try:
        story=api('postStory',{'business_connection_id':job['connection'],'active_period':str(PERIOD),'content':json.dumps({'type':'video','video':'attach://story_video','duration':10,'cover_frame_timestamp':0,'is_animation':True}),'areas':json.dumps([area])},files={'story_video':('story.mp4',video,'video/mp4')})
        set_state(ident,'published',story_id=story['id'])
        if INTERVAL:
            with DB: DB.execute("UPDATE jobs SET due=MAX(due,?) WHERE owner=? AND state='pending'",(time.time()+INTERVAL,owner))
    except ApiError as e:
        if e.code==429 and job['attempts']<4:
            with DB: DB.execute("UPDATE jobs SET state='pending',due=? WHERE id=?",(time.time()+max(1,e.retry_after),ident))
        else: set_state(ident,'uncertain' if e.code>=500 else 'failed',f'Publication API error {e.code}: {e.description}')
    except Exception as e: set_state(ident,'uncertain',f'Upload outcome unknown: {type(e).__name__}')
    return True

def channel_prices(caption):
    # Prices are copied from the successful Poster publication, not guessed by AI.
    if not re.search(r'^\s*i\s*phone\s+\d+',caption,re.I): return None
    if not re.search(r'Xotira\s*:',caption,re.I): return None
    def amount(pattern):
        found=re.findall(pattern,caption,re.I|re.M)
        if len(found)!=1: raise ValueError('Missing or ambiguous channel price')
        return int(re.sub(r'\s+','',found[0]))
    try:
        row={'cash':amount(r'Narxi\s*:\s*([\d ]+)\s*\    if 'business_connection' in update:
        register_connection(update['business_connection']); return
    m=update.get('message') or {}; uid=(m.get('from') or {}).get('id')
    if not uid or (m.get('chat') or {}).get('type')!='private': return
    text=m.get('text','').strip()
    if text=='/id': notify(uid,f'Telegram ID: {uid}'); return
    if uid not in OPERATORS:
        if text=='/start': notify(uid,f'Telegram ID: {uid}. Akkauntni ulash uchun administratorga murojaat qiling.')
        return
    if text in ('/start',START): notify(uid,'Rasmlarni MePhone Poster botiga yuboring. Rasmiy kanalda yangi mahsulot posti chiqishi bilan storylar avtomatik joylanadi.' if SOURCE_CHANNEL else 'Bir yoki bir nechta telefon rasmini yuboring. Storylar ulangan ruxsatli akkauntlarga avtomatik joylanadi.',True)
    elif text in ('/status',STATUS):
        count=sum(1 for a in DB.execute('SELECT owner FROM accounts WHERE enabled=1 AND stories=1') if a['owner'] in OWNERS)
        states={r['state']:r['n'] for r in DB.execute('SELECT state,COUNT(*) n FROM jobs GROUP BY state')}
        last=DB.execute("SELECT state,reason FROM jobs WHERE state IN ('failed','uncertain','cancelled') AND reason IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        if last: notify(uid,f"Oxirgi xato: {last['reason']}")
        notify(uid,f"Ulangan akkauntlar: {count}/{len(OWNERS)}\nNavbatda: {states.get('pending',0)}\nJoylangan (jami): {states.get('published',0)}\nXato: {states.get('failed',0)}\nTasdiqlanmagan: {states.get('uncertain',0)}\nBekor qilingan: {states.get('cancelled',0)}",True)
    elif text in ('/stopall',STOP):
        with DB: n=DB.execute("UPDATE jobs SET state='cancelled',reason='Operator stop' WHERE state='pending'").rowcount
        notify(uid,f'{n} ta navbatdagi story bekor qilindi. Joylangan storylar saqlandi.',True)
    elif m.get('photo') or (m.get('document') or {}).get('mime_type','').startswith('image/'):
        if SOURCE_CHANNEL:
            notify(uid,'Rasmlarni faqat MePhone Poster botiga yuboring. Story rasmiy kanal postidan avtomatik yaratiladi.'); return
        count=enqueue(uid,m)
        if count: notify(uid,f'Rasm qabul qilindi: {count} ta akkaunt uchun navbatga qo‘shildi.')

def main():
    if not TOKEN or not OPERATORS: raise SystemExit('Configure TELEGRAM_BOT_TOKEN and ALLOWED_USER_IDS')
    if PERIOD not in (21600,43200,86400,172800): raise SystemExit('Invalid STORY_ACTIVE_PERIOD')
    init_db(PATH); api('deleteWebhook',{'drop_pending_updates':False})
    row=DB.execute("SELECT val FROM meta WHERE key='offset'").fetchone(); offset=int(row['val']) if row else 0
    LOG.info('Stories V3 worker started; operators=%d target owners=%d; channel trigger=%s',len(OPERATORS),len(OWNERS),bool(SOURCE_CHANNEL))
    if not SOURCE_CHANNEL and not os.getenv('OPENAI_API_KEY'): LOG.warning('Direct photo recognition requires OPENAI_API_KEY')
    busy=False
    while True:
        try:
            updates=api('getUpdates',{'offset':offset,'timeout':0 if busy else 5,'allowed_updates':['message','business_connection','channel_post','my_chat_member']})
            for u in updates:
                handle(u); offset=u['update_id']+1
                with DB: DB.execute("INSERT OR REPLACE INTO meta VALUES ('offset',?)",(str(offset),))
            if len(updates)==100: busy=True; continue
            busy=process_one()
        except Exception as exc:
            LOG.warning('Worker error: %s',type(exc).__name__); time.sleep(5)

if __name__=='__main__': main()
)}
        for n in (3,6,9,12): row['m'+str(n)]=amount(r'(?<!\d)'+str(n)+r'\s*oy\s*[-–—]\s*([\d ]+)\s*\    if 'business_connection' in update:
        register_connection(update['business_connection']); return
    m=update.get('message') or {}; uid=(m.get('from') or {}).get('id')
    if not uid or (m.get('chat') or {}).get('type')!='private': return
    text=m.get('text','').strip()
    if text=='/id': notify(uid,f'Telegram ID: {uid}'); return
    if uid not in OPERATORS:
        if text=='/start': notify(uid,f'Telegram ID: {uid}. Akkauntni ulash uchun administratorga murojaat qiling.')
        return
    if text in ('/start',START): notify(uid,'Bir yoki bir nechta telefon rasmini yuboring. Storylar ulangan ruxsatli akkauntlarga avtomatik joylanadi.',True)
    elif text in ('/status',STATUS):
        count=sum(1 for a in DB.execute('SELECT owner FROM accounts WHERE enabled=1 AND stories=1') if a['owner'] in OWNERS)
        states={r['state']:r['n'] for r in DB.execute('SELECT state,COUNT(*) n FROM jobs GROUP BY state')}
        last=DB.execute("SELECT state,reason FROM jobs WHERE state IN ('failed','uncertain','cancelled') AND reason IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        if last: notify(uid,f"Oxirgi xato: {last['reason']}")
        notify(uid,f"Ulangan akkauntlar: {count}/{len(OWNERS)}\nNavbatda: {states.get('pending',0)}\nJoylangan (jami): {states.get('published',0)}\nXato: {states.get('failed',0)}\nTasdiqlanmagan: {states.get('uncertain',0)}\nBekor qilingan: {states.get('cancelled',0)}",True)
    elif text in ('/stopall',STOP):
        with DB: n=DB.execute("UPDATE jobs SET state='cancelled',reason='Operator stop' WHERE state='pending'").rowcount
        notify(uid,f'{n} ta navbatdagi story bekor qilindi. Joylangan storylar saqlandi.',True)
    elif m.get('photo') or (m.get('document') or {}).get('mime_type','').startswith('image/'):
        count=enqueue(uid,m)
        if count: notify(uid,f'Rasm qabul qilindi: {count} ta akkaunt uchun navbatga qo‘shildi.'+(' Narx aniqlash uchun OPENAI_API_KEY sozlanishi kerak.' if not os.getenv('OPENAI_API_KEY') else ''))

def main():
    if not TOKEN or not OPERATORS: raise SystemExit('Configure TELEGRAM_BOT_TOKEN and ALLOWED_USER_IDS')
    if PERIOD not in (21600,43200,86400,172800): raise SystemExit('Invalid STORY_ACTIVE_PERIOD')
    init_db(PATH); api('deleteWebhook',{'drop_pending_updates':False})
    row=DB.execute("SELECT val FROM meta WHERE key='offset'").fetchone(); offset=int(row['val']) if row else 0
    LOG.info('Stories V2 worker started; operators=%d target owners=%d; vision configured=%s',len(OPERATORS),len(OWNERS),bool(os.getenv('OPENAI_API_KEY')))
    if not os.getenv('OPENAI_API_KEY'): LOG.warning('Uploads paused until OPENAI_API_KEY is configured')
    busy=False
    while True:
        try:
            updates=api('getUpdates',{'offset':offset,'timeout':0 if busy else 5,'allowed_updates':['message','business_connection']})
            for u in updates:
                handle(u); offset=u['update_id']+1
                with DB: DB.execute("INSERT OR REPLACE INTO meta VALUES ('offset',?)",(str(offset),))
            if len(updates)==100: busy=True; continue
            busy=process_one()
        except Exception as exc:
            LOG.warning('Worker error: %s',type(exc).__name__); time.sleep(5)

if __name__=='__main__': main()
)
        if not all(v>0 for v in row.values()): return None
        return row
    except ValueError: return None

def handle(update):
    if 'channel_post' in update:
        post=update['channel_post']; chat=post.get('chat') or {}
        if not SOURCE_CHANNEL or chat.get('id')!=SOURCE_CHANNEL or not post.get('photo'): return
        row=channel_prices(post.get('caption') or '')
        if row is None:
            LOG.info('Ignored channel post %s: no complete product pricing',post.get('message_id')); return
        LOG.info('Official channel product detected: message=%s',post['message_id'])
        count=enqueue(SOURCE_CHANNEL,post,row)
        LOG.info('Channel post %s: %s story jobs queued',post['message_id'],count)
        return
    if 'business_connection' in update:
        register_connection(update['business_connection']); return
    m=update.get('message') or {}; uid=(m.get('from') or {}).get('id')
    if not uid or (m.get('chat') or {}).get('type')!='private': return
    text=m.get('text','').strip()
    if text=='/id': notify(uid,f'Telegram ID: {uid}'); return
    if uid not in OPERATORS:
        if text=='/start': notify(uid,f'Telegram ID: {uid}. Akkauntni ulash uchun administratorga murojaat qiling.')
        return
    if text in ('/start',START): notify(uid,'Bir yoki bir nechta telefon rasmini yuboring. Storylar ulangan ruxsatli akkauntlarga avtomatik joylanadi.',True)
    elif text in ('/status',STATUS):
        count=sum(1 for a in DB.execute('SELECT owner FROM accounts WHERE enabled=1 AND stories=1') if a['owner'] in OWNERS)
        states={r['state']:r['n'] for r in DB.execute('SELECT state,COUNT(*) n FROM jobs GROUP BY state')}
        last=DB.execute("SELECT state,reason FROM jobs WHERE state IN ('failed','uncertain','cancelled') AND reason IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        if last: notify(uid,f"Oxirgi xato: {last['reason']}")
        notify(uid,f"Ulangan akkauntlar: {count}/{len(OWNERS)}\nNavbatda: {states.get('pending',0)}\nJoylangan (jami): {states.get('published',0)}\nXato: {states.get('failed',0)}\nTasdiqlanmagan: {states.get('uncertain',0)}\nBekor qilingan: {states.get('cancelled',0)}",True)
    elif text in ('/stopall',STOP):
        with DB: n=DB.execute("UPDATE jobs SET state='cancelled',reason='Operator stop' WHERE state='pending'").rowcount
        notify(uid,f'{n} ta navbatdagi story bekor qilindi. Joylangan storylar saqlandi.',True)
    elif m.get('photo') or (m.get('document') or {}).get('mime_type','').startswith('image/'):
        count=enqueue(uid,m)
        if count: notify(uid,f'Rasm qabul qilindi: {count} ta akkaunt uchun navbatga qo‘shildi.'+(' Narx aniqlash uchun OPENAI_API_KEY sozlanishi kerak.' if not os.getenv('OPENAI_API_KEY') else ''))

def main():
    if not TOKEN or not OPERATORS: raise SystemExit('Configure TELEGRAM_BOT_TOKEN and ALLOWED_USER_IDS')
    if PERIOD not in (21600,43200,86400,172800): raise SystemExit('Invalid STORY_ACTIVE_PERIOD')
    init_db(PATH); api('deleteWebhook',{'drop_pending_updates':False})
    row=DB.execute("SELECT val FROM meta WHERE key='offset'").fetchone(); offset=int(row['val']) if row else 0
    LOG.info('Stories V2 worker started; operators=%d target owners=%d; vision configured=%s',len(OPERATORS),len(OWNERS),bool(os.getenv('OPENAI_API_KEY')))
    if not os.getenv('OPENAI_API_KEY'): LOG.warning('Uploads paused until OPENAI_API_KEY is configured')
    busy=False
    while True:
        try:
            updates=api('getUpdates',{'offset':offset,'timeout':0 if busy else 5,'allowed_updates':['message','business_connection']})
            for u in updates:
                handle(u); offset=u['update_id']+1
                with DB: DB.execute("INSERT OR REPLACE INTO meta VALUES ('offset',?)",(str(offset),))
            if len(updates)==100: busy=True; continue
            busy=process_one()
        except Exception as exc:
            LOG.warning('Worker error: %s',type(exc).__name__); time.sleep(5)

if __name__=='__main__': main()
