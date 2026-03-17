from flask import Flask, render_template, request, redirect, url_for, jsonify, session
import json
import os
import threading
import time
import asyncio
import socket
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
)
from telethon.errors import FloodWaitError, ApiIdInvalidError
from telethon.network import ConnectionTcpFull

# 连接相关参数：避免“卡着一直等”
CONNECT_TIMEOUT_SECONDS = 10

def format_exception(e: Exception) -> str:
    name = type(e).__name__
    msg = str(e).strip()
    if msg:
        return f"{name}: {msg}"
    # 有些异常（如 TimeoutError()）str 为空
    return f"{name}: {repr(e)}"

# 设置asyncio事件循环策略，避免多线程问题
asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# 代理配置（如果需要）
# 格式: ('socks5', '代理地址', 端口, True, '用户名', '密码')
# 或者: ('http', '代理地址', 端口)
# 如果没有代理，设置为 None
# PROXY = None  # 例如: ('socks5', '127.0.0.1', 1080, True, 'username', 'password')
# 默认代理（优先使用config里的配置）
PROXY = None
app = Flask(__name__)
app.config['SECRET_KEY'] = 'your-secret-key'

# 内置的API ID和API Hash（使用多个备选值）
# 备选值1: tg-signer默认值
DEFAULT_API_ID = 611335
DEFAULT_API_HASH = "d524b414d21f4d37f08684c1df41ac9c"

# 备选值2: 可能有效的其他值
ALT_API_ID = 2040
ALT_API_HASH = "b18441a1ff607e10a989891a5462e627"

# 确保必要的目录存在
os.makedirs('data', exist_ok=True)
os.makedirs('media', exist_ok=True)
os.makedirs('media/audio', exist_ok=True)
os.makedirs('media/video', exist_ok=True)
os.makedirs('media/text', exist_ok=True)

# 账号数据文件路径
ACCOUNTS_FILE = 'data/accounts.json'
# 配置文件路径
CONFIG_FILE = 'data/config.json'

# 加载账号数据
def load_accounts():
    if os.path.exists(ACCOUNTS_FILE):
        with open(ACCOUNTS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    return {}

# 保存账号数据
def save_accounts(accounts):
    with open(ACCOUNTS_FILE, 'w', encoding='utf-8') as f:
        json.dump(accounts, f, ensure_ascii=False, indent=2)

# 加载配置
def load_config():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            cfg = json.load(f)
            # 兜底补齐字段（老配置文件无proxy字段时）
            if 'proxy' not in cfg:
                cfg['proxy'] = {
                    'enabled': False,
                    'type': 'socks5',
                    'host': '',
                    'port': 0,
                    'username': '',
                    'password': ''
                }
            return cfg
    return {
        'interval_minutes': 20,
        'proxy': {
            'enabled': False,
            'type': 'socks5',   # socks5 / http
            'host': '',
            'port': 0,
            'username': '',
            'password': ''
        },
        'message_groups': [
            {'id': '1', 'name': '消息组1', 'order': 1, 'messages': [{'type': 'text', 'content': '你好，欢迎私信'}]}
        ],
        'media_files': {
            'audio': [],
            'video': [],
            'text': []
        }
    }

# 保存配置
def save_config(config):
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, ensure_ascii=False, indent=2)

# 全局变量
accounts = load_accounts()
config = load_config()
clients = {}
client_loops = {}
# message_queue: {account_id: {chat_id: {"last_sent": ts, "group_index": int}}}
message_queue = {}

def ensure_account_defaults():
    """为老账号补齐 auto_reply_enabled 等字段"""
    changed = False
    for aid, acc in accounts.items():
        if 'auto_reply_enabled' not in acc:
            acc['auto_reply_enabled'] = False
            changed = True
    if changed:
        save_accounts(accounts)

def get_sorted_message_groups():
    """按 order 排序的消息组列表"""
    groups = config.get('message_groups', [])
    for i, g in enumerate(groups):
        if 'order' not in g:
            g['order'] = i + 1
    return sorted(groups, key=lambda x: int(x.get('order', 999)))

def send_message_group(client, loop, chat_id, group):
    """发送一个消息组（文本+媒体）"""
    for msg in group.get('messages', []):
        try:
            if msg.get('type') == 'text':
                fut = asyncio.run_coroutine_threadsafe(
                    client.send_message(chat_id, msg.get('content', '')), loop)
                fut.result(timeout=30)
            else:
                fp = os.path.join('media', msg.get('type', ''), msg.get('content', ''))
                if os.path.exists(fp):
                    fut = asyncio.run_coroutine_threadsafe(
                        client.send_file(chat_id, fp), loop)
                    fut.result(timeout=60)
        except Exception:
            pass

ensure_account_defaults()

def get_proxy_config():
    """从config中构造Telethon proxy参数。"""
    proxy_cfg = (config or {}).get('proxy') or {}
    enabled = bool(proxy_cfg.get('enabled'))
    if not enabled:
        return PROXY

    host = (proxy_cfg.get('host') or '').strip()
    port = int(proxy_cfg.get('port') or 0)
    ptype = (proxy_cfg.get('type') or 'socks5').strip().lower()
    username = (proxy_cfg.get('username') or '').strip()
    password = (proxy_cfg.get('password') or '').strip()

    if not host or not port:
        return PROXY

    if username or password:
        return (ptype, host, port, True, username or None, password or None)
    return (ptype, host, port)

def get_proxy_candidates():
    """同一端口可能是 mixed/http/socks，按顺序尝试。"""
    proxy_cfg = (config or {}).get('proxy') or {}
    enabled = bool(proxy_cfg.get('enabled'))
    if not enabled:
        return [None]

    host = (proxy_cfg.get('host') or '').strip()
    port = int(proxy_cfg.get('port') or 0)
    username = (proxy_cfg.get('username') or '').strip()
    password = (proxy_cfg.get('password') or '').strip()
    if not host or not port:
        return [None]

    # 先用配置的类型，再fallback到 socks5/http（Clash mixed 常见）
    ptype = (proxy_cfg.get('type') or 'socks5').strip().lower()
    types = [ptype]
    for t in ('socks5', 'http'):
        if t not in types:
            types.append(t)

    out = []
    for t in types:
        if username or password:
            out.append((t, host, port, True, username or None, password or None))
        else:
            out.append((t, host, port))
    # 去重保持顺序
    uniq = []
    for item in out:
        if item not in uniq:
            uniq.append(item)
    return uniq

# 初始化客户端
def init_client(account_id, loop=None):
    account = accounts.get(account_id)
    if not account:
        return None
    
    api_id = account.get('api_id')
    api_hash = account.get('api_hash')
    session_string = account.get('session_string', '')
    
    if not api_id or not api_hash:
        return None
    
    client = TelegramClient(
        StringSession(session_string), 
        api_id, 
        api_hash,
        loop=loop,
        connection=ConnectionTcpFull,
        connection_retries=5,
        request_retries=5,
        timeout=30,
        proxy=get_proxy_config(),
        device_model='PC',
        system_version='Windows 10',
        app_version='1.0.0',
        lang_code='zh-CN'
    )
    return client

# 启动客户端
def start_client(account_id):
    # 每个账号独立线程 + 独立事件循环，避免跨线程loop导致连接/监听不稳定
    if account_id in clients and account_id in client_loops:
        return True

    def runner():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        client = init_client(account_id, loop=loop)
        if not client:
            return

        async def boot():
            await asyncio.wait_for(client.connect(), timeout=CONNECT_TIMEOUT_SECONDS)
            if not await client.is_user_authorized():
                return

            @client.on(events.NewMessage(incoming=True))
            async def handle_new_message(event):
                # 仅处理私聊消息，忽略群组/频道
                if event.chat_id <= 0:
                    return
                acc = accounts.get(account_id)
                if not acc or not acc.get('auto_reply_enabled'):
                    return

                groups = get_sorted_message_groups()
                if not groups:
                    return
                # 发送第一组消息
                try:
                    for msg in groups[0].get('messages', []):
                        if msg.get('type') == 'text':
                            await event.respond(msg.get('content', ''))
                        else:
                            fp = os.path.join('media', msg.get('type', ''), msg.get('content', ''))
                            if os.path.exists(fp):
                                await event.client.send_file(event.chat_id, fp)
                except Exception:
                    pass

                if account_id not in message_queue:
                    message_queue[account_id] = {}
                message_queue[account_id][event.chat_id] = {
                    'last_sent': time.time(),
                    'group_index': 0
                }

            clients[account_id] = client
            client_loops[account_id] = loop

        try:
            loop.run_until_complete(boot())
            loop.run_forever()
        finally:
            try:
                loop.run_until_complete(client.disconnect())
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass

    threading.Thread(target=runner, daemon=True).start()
    return True

# 定时发送消息（每隔 interval 发送下一组）
def schedule_messages():
    while True:
        time.sleep(60)  # 每分钟检查一次
        current_time = time.time()
        interval_sec = config.get('interval_minutes', 20) * 60
        groups = get_sorted_message_groups()

        for account_id, chats in list(message_queue.items()):
            acc = accounts.get(account_id)
            if not acc or not acc.get('auto_reply_enabled'):
                continue
            client = clients.get(account_id)
            loop = client_loops.get(account_id)
            if not client or not loop:
                continue

            for chat_id, data in list(chats.items()):
                if isinstance(data, (int, float)):
                    data = {'last_sent': data, 'group_index': 0}
                last_sent = data.get('last_sent', 0)
                group_index = data.get('group_index', 0)
                if current_time - last_sent < interval_sec or not groups:
                    continue
                # 循环发送：到最后一组后，从第1组重新开始
                next_index = (group_index + 1) % len(groups)
                send_message_group(client, loop, chat_id, groups[next_index])
                message_queue[account_id][chat_id] = {
                    'last_sent': current_time,
                    'group_index': next_index
                }

# 启动定时发送线程
threading.Thread(target=schedule_messages, daemon=True).start()

@app.route('/')
def index():
    return render_template('index.html', accounts=accounts, config=config, sorted_groups=get_sorted_message_groups())

@app.route('/add_account', methods=['GET', 'POST'])
def add_account():
    if request.method == 'POST':
        account_name = request.form['account_name']
        phone = request.form['phone']
        
        # 使用内置的API ID和API Hash（优先DEFAULT，失败时再尝试ALT）
        api_candidates = [
            (DEFAULT_API_ID, DEFAULT_API_HASH),
            (ALT_API_ID, ALT_API_HASH),
        ]
        
        # 创建新的事件循环
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        
        # 生成一个唯一的session_id
        session_id = f"{account_name}_{phone.replace('+', '').replace(' ', '')}"
        
        client = None
        api_id = None
        api_hash = None
        
        async def auth():
            try:
                nonlocal client, api_id, api_hash

                last_err = None
                for cand_id, cand_hash in api_candidates:
                    try:
                        api_id, api_hash = cand_id, cand_hash
                        last_proxy_err = None
                        for proxy_item in get_proxy_candidates():
                            client = TelegramClient(
                                StringSession(),
                                api_id,
                                api_hash,
                                connection=ConnectionTcpFull,
                                connection_retries=3,
                                request_retries=3,
                                timeout=10,
                                proxy=proxy_item,
                                device_model='PC',
                                system_version='Windows 10',
                                app_version='1.0.0',
                                lang_code='zh-CN'
                            )
                            try:
                                await asyncio.wait_for(client.connect(), timeout=CONNECT_TIMEOUT_SECONDS)
                                break
                            except Exception as e:
                                last_proxy_err = e
                                try:
                                    await client.disconnect()
                                except Exception:
                                    pass
                                client = None
                        if client is None:
                            raise last_proxy_err if last_proxy_err else TimeoutError()

                        if await client.is_user_authorized():
                            user = await client.get_me()
                            return {'status': 'success', 'user': user.first_name or user.username}

                        # Telethon 不同版本 send_code_request 参数不一致：
                        # 新版不支持 allow_app_hash，这里只传最通用的参数
                        result = await client.send_code_request(phone, force_sms=False)
                        session['phone_code_hash'] = result.phone_code_hash
                        session['session_id'] = session_id
                        session['api_id'] = api_id
                        session['api_hash'] = api_hash
                        session['phone'] = phone
                        session['account_name'] = account_name
                        session['session_string'] = client.session.save()
                        return {'status': 'code_needed', 'phone': phone}
                    except PhoneNumberInvalidError:
                        return {'status': 'error', 'message': '无效的电话号码'}
                    except ApiIdInvalidError:
                        # API ID/Hash 不可用（通常是填了错误的或被风控）
                        last_err = ApiIdInvalidError()
                    except FloodWaitError as e:
                        # 触发频控，必须等待
                        return {
                            'status': 'error',
                            'message': f'触发Telegram频控（FloodWait），请等待 {e.seconds} 秒后再试',
                        }
                    except TimeoutError as e:
                        # 网络/代理问题最常见
                        return {
                            'status': 'error',
                            'message': (
                                '连接Telegram超时（10060/Timeout）。'
                                '如果你在用Clash/V2RayN但不是TUN全局模式，需要在首页启用代理并填写本地端口。'
                                f' 详情：{format_exception(e)}'
                            ),
                        }
                    except Exception as e:
                        last_err = e
                    finally:
                        try:
                            if client:
                                await client.disconnect()
                        except Exception:
                            pass

                return {
                    'status': 'error',
                    'message': f"发送验证码失败: {format_exception(last_err) if last_err else '未知错误'}"
                }
            except Exception as e:
                return {'status': 'error', 'message': f'连接失败: {str(e)}'}
        
        try:
            result = loop.run_until_complete(auth())
        except Exception as e:
            result = {'status': 'error', 'message': f'系统错误: {str(e)}'}
        finally:
            try:
                if client:
                    client.disconnect()
            except:
                pass
            loop.close()
        
        if result['status'] == 'code_needed':
            return render_template('verify_code.html', account_name=account_name, phone=phone)
        elif result['status'] == 'success':
            account_id = str(len(accounts) + 1)
            accounts[account_id] = {
                'name': account_name,
                'api_id': api_id,
                'api_hash': api_hash,
                'phone': phone,
                'user': result['user'],
                'status': 'online',
                'auto_reply_enabled': False
            }
            save_accounts(accounts)
            start_client(account_id)
            return redirect(url_for('index'))
        else:
            return render_template('add_account.html', error=result['message'])
    return render_template('add_account.html')

@app.route('/qr_login', methods=['POST'])
def qr_login():
    account_name = request.form['account_name']
    
    # 使用内置API，避免不明来源的api_id/api_hash导致API_ID_INVALID
    api_id = DEFAULT_API_ID
    api_hash = DEFAULT_API_HASH
    
    # 生成一个唯一的session_id
    session_id = f"qr_{account_name}_{int(time.time())}"
    
    # 创建新的事件循环
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    
    # 初始化客户端
    client = TelegramClient(
        StringSession(), 
        api_id, 
        api_hash,
        proxy=get_proxy_config(),
        device_model='PC',
        system_version='Windows 10',
        app_version='1.0.0',
        lang_code='zh-CN'
    )
    
    async def generate_qr():
        await asyncio.wait_for(client.connect(), timeout=CONNECT_TIMEOUT_SECONDS)
        if not await client.is_user_authorized():
            qr_login_obj = await client.qr_login()
            
            # 生成二维码图片的base64数据
            import base64
            from io import BytesIO
            import qrcode
            
            qr = qrcode.QRCode(
                version=1,
                error_correction=qrcode.constants.ERROR_CORRECT_L,
                box_size=10,
                border=4,
            )
            qr.add_data(qr_login_obj.url)
            qr.make(fit=True)
            
            img = qr.make_image(fill_color="black", back_color="white")
            buffered = BytesIO()
            img.save(buffered, format="PNG")
            img_str = base64.b64encode(buffered.getvalue()).decode()
            
            return {'status': 'qr_needed', 'qr_code': img_str, 'qr_login_obj': qr_login_obj, 'client': client, 'session_id': session_id}
        else:
            session_string = client.session.save()
            user = await client.get_me()
            return {'status': 'success', 'session_string': session_string, 'user': user.first_name or user.username}
    
    try:
        result = loop.run_until_complete(generate_qr())
    except Exception as e:
        loop.close()
        return render_template('add_account.html', error=f'生成二维码失败: {str(e)}')
    
    if result['status'] == 'qr_needed':
        # 保存客户端和qr_login_obj到全局变量，以便后续检查
        global qr_clients
        if 'qr_clients' not in globals():
            qr_clients = {}
        qr_clients[session_id] = {
            'client': result['client'],
            'qr_login_obj': result['qr_login_obj'],
            'account_name': account_name,
            'api_id': api_id,
            'api_hash': api_hash,
            'loop': loop
        }
        return render_template('qr_login.html', account_name=account_name, qr_code=result['qr_code'], session_id=session_id)
    elif result['status'] == 'success':
        account_id = str(len(accounts) + 1)
        accounts[account_id] = {
            'name': account_name,
            'api_id': api_id,
            'api_hash': api_hash,
            'phone': '扫码登录',
            'user': result['user'],
            'session_string': result['session_string'],
            'status': 'online',
            'auto_reply_enabled': False
        }
        save_accounts(accounts)
        start_client(account_id)
        loop.close()
        return redirect(url_for('index'))
    else:
        loop.close()
        return render_template('add_account.html', error='生成二维码失败')

@app.route('/check_qr_login/<session_id>', methods=['GET'])
def check_qr_login(session_id):
    """检查扫码登录状态"""
    global qr_clients
    if 'qr_clients' not in globals() or session_id not in qr_clients:
        return jsonify({'status': 'error', 'message': '二维码已过期'})
    
    qr_data = qr_clients[session_id]
    client = qr_data['client']
    qr_login_obj = qr_data['qr_login_obj']
    account_name = qr_data['account_name']
    api_id = qr_data['api_id']
    api_hash = qr_data['api_hash']
    loop = qr_data['loop']
    
    async def check_login():
        try:
            # 检查是否登录成功
            logged_in = await qr_login_obj.wait(timeout=1)
            if logged_in:
                # 登录成功，获取session_string和用户信息
                session_string = client.session.save()
                user = await client.get_me()
                return {'status': 'success', 'session_string': session_string, 'user': user.first_name or user.username}
            else:
                # 二维码可能已过期，重新生成
                try:
                    await qr_login_obj.recreate()
                    # 生成新的二维码
                    import base64
                    from io import BytesIO
                    import qrcode
                    
                    qr = qrcode.QRCode(
                        version=1,
                        error_correction=qrcode.constants.ERROR_CORRECT_L,
                        box_size=10,
                        border=4,
                    )
                    qr.add_data(qr_login_obj.url)
                    qr.make(fit=True)
                    
                    img = qr.make_image(fill_color="black", back_color="white")
                    buffered = BytesIO()
                    img.save(buffered, format="PNG")
                    img_str = base64.b64encode(buffered.getvalue()).decode()
                    
                    return {'status': 'qr_needed', 'qr_code': img_str}
                except Exception as e:
                    return {'status': 'error', 'message': f'二维码已过期: {str(e)}'}
        except Exception as e:
            return {'status': 'error', 'message': f'检查登录状态失败: {str(e)}'}
    
    try:
        result = loop.run_until_complete(check_login())
    except Exception as e:
        result = {'status': 'error', 'message': f'系统错误: {str(e)}'}
    
    if result['status'] == 'success':
        # 登录成功，保存账号
        account_id = str(len(accounts) + 1)
        accounts[account_id] = {
            'name': account_name,
            'api_id': api_id,
            'api_hash': api_hash,
            'phone': '扫码登录',
            'user': result['user'],
            'session_string': result['session_string'],
            'status': 'online',
            'auto_reply_enabled': False
        }
        save_accounts(accounts)
        start_client(account_id)
        
        # 清理资源
        if session_id in qr_clients:
            del qr_clients[session_id]
        try:
            loop.run_until_complete(client.disconnect())
            loop.close()
        except:
            pass
    
    return jsonify(result)

@app.route('/verify_code', methods=['POST'])
def verify_code():
    account_name = request.form['account_name']
    phone = request.form['phone']
    code = request.form['code']
    password = request.form.get('password', '')
    
    # 从session中获取保存的信息
    phone_code_hash = session.get('phone_code_hash')
    session_id = session.get('session_id')
    api_id = session.get('api_id')
    api_hash = session.get('api_hash')
    session_string = session.get('session_string')
    
    if not all([phone_code_hash, session_id, api_id, api_hash, session_string]):
        return render_template('add_account.html', error='登录信息丢失，请重新开始登录流程')
    
    # 创建新的事件循环
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    
    # 使用StringSession初始化客户端，必须用代理（与发验证码时一致）
    client = TelegramClient(
        StringSession(session_string), 
        api_id, 
        api_hash,
        connection=ConnectionTcpFull,
        connection_retries=3,
        request_retries=3,
        timeout=10,
        proxy=get_proxy_config(),
        device_model='PC',
        system_version='Windows 10',
        app_version='1.0.0',
        lang_code='zh-CN'
    )
    
    async def verify():
        try:
            await asyncio.wait_for(client.connect(), timeout=CONNECT_TIMEOUT_SECONDS)
            try:
                # 使用session中保存的phone_code_hash
                await client.sign_in(
                    phone=phone, 
                    code=code,
                    phone_code_hash=phone_code_hash
                )
            except SessionPasswordNeededError:
                if not password:
                    return {'status': 'password_needed'}
                await client.sign_in(password=password)
            except PhoneCodeInvalidError:
                return {'status': 'error', 'message': '验证码无效'}
            except Exception as e:
                return {'status': 'error', 'message': f'登录失败: {str(e)}'}
            
            # 登录成功，获取用户信息
            user = await client.get_me()
            # 保存最终的session_string
            final_session_string = client.session.save()
            
            return {'status': 'success', 'user': user.first_name or user.username, 'session_string': final_session_string}
        except Exception as e:
            return {'status': 'error', 'message': f'连接失败: {format_exception(e)}'}
    
    try:
        result = loop.run_until_complete(verify())
    except Exception as e:
        result = {'status': 'error', 'message': f'系统错误: {format_exception(e)}'}
    finally:
        try:
            client.disconnect()
        except Exception:
            pass
        loop.close()
    
    if result['status'] == 'password_needed':
        return render_template('verify_password.html', account_name=account_name, phone=phone, code=code)
    elif result['status'] == 'success':
        account_id = str(len(accounts) + 1)
        accounts[account_id] = {
            'name': account_name,
            'api_id': api_id,
            'api_hash': api_hash,
            'phone': phone,
            'user': result['user'],
            'session_string': result['session_string'],
            'status': 'online',
            'auto_reply_enabled': False
        }
        save_accounts(accounts)
        start_client(account_id)
        
        # 清除session中的临时信息
        session.pop('phone_code_hash', None)
        session.pop('session_id', None)
        session.pop('api_id', None)
        session.pop('api_hash', None)
        session.pop('phone', None)
        session.pop('account_name', None)
        session.pop('session_string', None)
        
        return redirect(url_for('index'))
    else:
        return render_template('verify_code.html', account_name=account_name, phone=phone, error=result['message'])

@app.route('/verify_password', methods=['POST'])
def verify_password():
    account_name = request.form['account_name']
    phone = request.form['phone']
    code = request.form['code']
    password = request.form['password']
    
    # 从session中获取保存的信息
    phone_code_hash = session.get('phone_code_hash')
    session_id = session.get('session_id')
    api_id = session.get('api_id')
    api_hash = session.get('api_hash')
    session_string = session.get('session_string')
    
    if not all([phone_code_hash, session_id, api_id, api_hash, session_string]):
        return render_template('add_account.html', error='登录信息丢失，请重新开始登录流程')
    
    # 创建新的事件循环
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    
    # 使用StringSession初始化客户端，必须用代理（与发验证码时一致）
    client = TelegramClient(
        StringSession(session_string), 
        api_id, 
        api_hash,
        connection=ConnectionTcpFull,
        connection_retries=3,
        request_retries=3,
        timeout=10,
        proxy=get_proxy_config(),
        device_model='PC',
        system_version='Windows 10',
        app_version='1.0.0',
        lang_code='zh-CN'
    )
    
    async def verify():
        await asyncio.wait_for(client.connect(), timeout=CONNECT_TIMEOUT_SECONDS)
        try:
            # 先尝试用验证码登录
            await client.sign_in(
                phone=phone, 
                code=code,
                phone_code_hash=phone_code_hash
            )
            # 如果需要密码，再使用密码登录
            await client.sign_in(password=password)
            
            # 登录成功，获取用户信息
            user = await client.get_me()
            # 保存最终的session_string
            final_session_string = client.session.save()
            
            return {'status': 'success', 'user': user.first_name or user.username, 'session_string': final_session_string}
        except Exception as e:
            return {'status': 'error', 'message': format_exception(e)}
    
    try:
        result = loop.run_until_complete(verify())
    except Exception as e:
        result = {'status': 'error', 'message': f'系统错误: {format_exception(e)}'}
    finally:
        try:
            client.disconnect()
        except Exception:
            pass
        loop.close()
    
    if result['status'] == 'success':
        account_id = str(len(accounts) + 1)
        accounts[account_id] = {
            'name': account_name,
            'api_id': api_id,
            'api_hash': api_hash,
            'phone': phone,
            'user': result['user'],
            'session_string': result['session_string'],
            'status': 'online',
            'auto_reply_enabled': False
        }
        save_accounts(accounts)
        start_client(account_id)
        
        # 清除session中的临时信息
        session.pop('phone_code_hash', None)
        session.pop('session_id', None)
        session.pop('api_id', None)
        session.pop('api_hash', None)
        session.pop('phone', None)
        session.pop('account_name', None)
        session.pop('session_string', None)
        
        return redirect(url_for('index'))
    else:
        return render_template('verify_password.html', account_name=account_name, phone=phone, code=code, error=result['message'])

@app.route('/delete_account/<account_id>')
def delete_account(account_id):
    if account_id in accounts:
        del accounts[account_id]
        save_accounts(accounts)
        if account_id in clients:
            try:
                clients[account_id].disconnect()
            except Exception:
                pass
            del clients[account_id]
        if account_id in client_loops:
            del client_loops[account_id]
        if account_id in message_queue:
            del message_queue[account_id]
    return redirect(url_for('index'))

@app.route('/toggle_auto_reply/<account_id>')
def toggle_auto_reply(account_id):
    if account_id in accounts:
        accounts[account_id]['auto_reply_enabled'] = not accounts[account_id].get('auto_reply_enabled', False)
        save_accounts(accounts)
    return redirect(url_for('index'))

@app.route('/message_group_move/<group_id>/<direction>')
def message_group_move(group_id, direction):
    groups = config.get('message_groups', [])
    for i, g in enumerate(groups):
        g.setdefault('order', i + 1)
    groups.sort(key=lambda x: int(x.get('order', 999)))
    idx = next((i for i, g in enumerate(groups) if str(g.get('id')) == str(group_id)), None)
    if idx is None:
        return redirect(url_for('index'))
    if direction == 'up' and idx > 0:
        groups[idx]['order'], groups[idx - 1]['order'] = groups[idx - 1]['order'], groups[idx]['order']
    elif direction == 'down' and idx < len(groups) - 1:
        groups[idx]['order'], groups[idx + 1]['order'] = groups[idx + 1]['order'], groups[idx]['order']
    save_config(config)
    return redirect(url_for('index'))


@app.route('/test_telegram', methods=['GET'])
def test_telegram():
    """测试当前网络/代理是否能连接Telegram。"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def run():
        proxy_cfg = (config or {}).get('proxy') or {}
        host = (proxy_cfg.get('host') or '').strip()
        port = int(proxy_cfg.get('port') or 0)

        tcp_proxy_ok = None
        tcp_proxy_err = None
        if proxy_cfg.get('enabled') and host and port:
            try:
                socket.create_connection((host, port), timeout=2).close()
                tcp_proxy_ok = True
            except Exception as e:
                tcp_proxy_ok = False
                tcp_proxy_err = format_exception(e)

        attempts = []
        for proxy_item in get_proxy_candidates():
            client = TelegramClient(
                StringSession(),
                DEFAULT_API_ID,
                DEFAULT_API_HASH,
                connection=ConnectionTcpFull,
                timeout=10,
                proxy=proxy_item,
                device_model='PC',
                system_version='Windows 10',
                app_version='1.0.0',
                lang_code='zh-CN',
            )
            try:
                await asyncio.wait_for(client.connect(), timeout=CONNECT_TIMEOUT_SECONDS)
                await client.disconnect()
                return {
                    'ok': True,
                    'message': '连接Telegram成功（网络/代理可用）',
                    'proxy_tcp_ok': tcp_proxy_ok,
                    'proxy_tcp_error': tcp_proxy_err,
                    'proxy_used': str(proxy_item),
                    'attempts': attempts,
                }
            except Exception as e:
                attempts.append({'proxy': str(proxy_item), 'error': format_exception(e)})
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass

        return {
            'ok': False,
            'message': '连接Telegram失败（所有代理类型尝试均失败）',
            'proxy_tcp_ok': tcp_proxy_ok,
            'proxy_tcp_error': tcp_proxy_err,
            'attempts': attempts,
        }

    try:
        result = loop.run_until_complete(run())
    finally:
        try:
            loop.close()
        except Exception:
            pass
    return jsonify(result)

@app.route('/update_config', methods=['POST'])
def update_config():
    config['interval_minutes'] = int(request.form.get('interval_minutes', 20))
    proxy_enabled = request.form.get('proxy_enabled') == 'on'
    proxy_type = request.form.get('proxy_type', 'socks5')
    proxy_host = request.form.get('proxy_host', '')
    proxy_port = request.form.get('proxy_port', '0')
    proxy_username = request.form.get('proxy_username', '')
    proxy_password = request.form.get('proxy_password', '')
    config['proxy'] = {
        'enabled': proxy_enabled,
        'type': proxy_type,
        'host': proxy_host,
        'port': int(proxy_port) if str(proxy_port).strip() else 0,
        'username': proxy_username,
        'password': proxy_password,
    }
    save_config(config)
    return redirect(url_for('index'))

@app.route('/upload_media', methods=['POST'])
def upload_media():
    media_type = request.form['media_type']
    file = request.files['file']
    
    if file:
        filename = file.filename
        file_path = os.path.join('media', media_type, filename)
        file.save(file_path)
        
        if media_type not in config['media_files']:
            config['media_files'][media_type] = []
        if filename not in config['media_files'][media_type]:
            config['media_files'][media_type].append(filename)
        save_config(config)
    
    return redirect(url_for('index'))

@app.route('/delete_media/<media_type>/<filename>')
def delete_media(media_type, filename):
    file_path = os.path.join('media', media_type, filename)
    if os.path.exists(file_path):
        os.remove(file_path)
    
    if media_type in config['media_files'] and filename in config['media_files'][media_type]:
        config['media_files'][media_type].remove(filename)
        save_config(config)
    
    return redirect(url_for('index'))

# 消息组管理路由
@app.route('/add_message_group', methods=['POST'])
def add_message_group():
    group_name = request.form['group_name']
    groups = config.get('message_groups', [])
    group_id = str(len(groups) + 1)
    max_order = max((g.get('order', i+1) for i, g in enumerate(groups)), default=0)
    groups.append({
        'id': group_id,
        'name': group_name,
        'order': max_order + 1,
        'messages': []
    })
    config['message_groups'] = groups
    save_config(config)
    return redirect(url_for('index'))

@app.route('/edit_message_group/<group_id>', methods=['POST'])
def edit_message_group(group_id):
    group_name = request.form['group_name']
    for group in config['message_groups']:
        if group['id'] == group_id:
            group['name'] = group_name
            break
    save_config(config)
    return redirect(url_for('index'))

@app.route('/delete_message_group/<group_id>')
def delete_message_group(group_id):
    config['message_groups'] = [group for group in config['message_groups'] if group['id'] != group_id]
    save_config(config)
    return redirect(url_for('index'))

@app.route('/add_message/<group_id>', methods=['POST'])
def add_message(group_id):
    message_type = request.form['message_type']
    content = request.form['content']
    
    for group in config['message_groups']:
        if group['id'] == group_id:
            group['messages'].append({
                'type': message_type,
                'content': content
            })
            break
    save_config(config)
    return redirect(url_for('index'))

@app.route('/delete_message/<group_id>/<message_index>')
def delete_message(group_id, message_index):
    message_index = int(message_index)
    for group in config['message_groups']:
        if group['id'] == group_id:
            if 0 <= message_index < len(group['messages']):
                del group['messages'][message_index]
            break
    save_config(config)
    return redirect(url_for('index'))

if __name__ == '__main__':
    # 作为脚本直接运行时仍然可以启动，但打包为 exe 时会通过 run.py 来启动
    app.run(host="127.0.0.1", port=5000, debug=True)
