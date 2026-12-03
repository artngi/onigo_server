import os
import random
import string
import time
from flask import Flask, request
from flask_socketio import SocketIO, emit, join_room, leave_room

app = Flask(__name__)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="eventlet")

# rooms[code] = {
#   'code': str (6桁数字),
#   'name': str,
#   'is_random': bool,
#   'host_sid': str or None,
#   'status': 'lobby' | 'starting' | 'playing',
#   'created_at': float,
#   'players': { sid: { 'sid': str, 'name': str, 'skin': dict, 'x': float, 'y': float, 'z': float, 'facing': float } },
#   'settings': { 'oni_count': int, 'run_count': int, 'oni_sids': list }, # oni_sids: 鬼として手動指定されたsidのリスト
#   'bot_host_sid': str or None,
#   'world_seed': int,
#   'theme': str
# }
rooms = {}
sid_to_room = {}

def generate_room_code():
    while True:
        code = ''.join(random.choices(string.digits, k=6))
        if code not in rooms:
            return code

def assign_bot_host(room):
    pids = list(room['players'].keys())
    if not pids:
        room['bot_host_sid'] = None
        return
    if room['bot_host_sid'] not in pids:
        room['bot_host_sid'] = pids[0]

def get_room_public_state(room):
    return {
        'code': room['code'],
        'name': room['name'],
        'is_random': room['is_random'],
        'host_sid': room['host_sid'],
        'bot_host_sid': room['bot_host_sid'],
        'status': room['status'],
        'settings': room['settings'],
        'players': list(room['players'].values()),
        'player_count': len(room['players']),
        'time_left': max(0, 15 - (time.time() - room['created_at'])) if room['is_random'] and room['status'] == 'lobby' else None
    }

def broadcast_room_state(code):
    room = rooms.get(code)
    if not room:
        return
    assign_bot_host(room)
    socketio.emit('room_state', get_room_public_state(room), room=code)

def remove_player_from_room(sid, notify=True):
    code = sid_to_room.pop(sid, None)
    if not code or code not in rooms:
        return
    room = rooms[code]
    leave_room(code, sid=sid)
    room['players'].pop(sid, None)

    if len(room['players']) == 0:
        del rooms[code]
        return

    if not room['is_random'] and room['host_sid'] == sid:
        room['host_sid'] = next(iter(room['players'].keys()))

    if notify:
        broadcast_room_state(code)

def start_room_match(code):
    room = rooms.get(code)
    if not room or room['status'] != 'lobby':
        return
    pids = list(room['players'].keys())
    if not pids:
        del rooms[code]
        return

    room['status'] = 'starting'
    assign_bot_host(room)

    # ホスト設定の鬼・逃げ人数を取得（合計スロット数を算出）
    oni_target = int(room['settings'].get('oni_count', 1))
    run_target = int(room['settings'].get('run_count', 11))
    total_slots = max(2, oni_target + run_target)

    player_list = [room['players'][s] for s in pids]
    random.shuffle(player_list)

    used_names = {p['name'] for p in player_list}
    slots = []
    for p in player_list:
        slots.append({
            'slot_id': p['sid'],
            'sid': p['sid'],
            'is_bot': False,
            'name': p['name'],
            'skin': p['skin']
        })

    bot_idx = 0
    while len(slots) < total_slots:
        bname = f"{random.choice(['プレイヤー', 'ボット'])}{random.randint(1000, 9999)}"
        if bname in used_names:
            continue
        used_names.add(bname)
        slots.append({
            'slot_id': f"bot_{bot_idx}",
            'sid': None,
            'is_bot': True,
            'name': bname,
            'skin': None
        })
        bot_idx += 1

    # 鬼の決定（完全ランダム、または指定がある場合）
    tag_slot_ids = set()
    oni_sids = room['settings'].get('oni_sids', [])

    if not room['is_random'] and oni_sids:
        for sl in slots:
            if sl['sid'] in oni_sids:
                tag_slot_ids.add(sl['slot_id'])

    candidates = [sl['slot_id'] for sl in slots if sl['slot_id'] not in tag_slot_ids]
    random.shuffle(candidates)
    while len(tag_slot_ids) < oni_target and candidates:
        tag_slot_ids.add(candidates.pop())
    # 候補が枯渇した場合は余剰スロットから強制割り当て
    while len(tag_slot_ids) < oni_target and len(slots) > len(tag_slot_ids):
        all_ids = [sl['slot_id'] for sl in slots if sl['slot_id'] not in tag_slot_ids]
        if all_ids:
            tag_slot_ids.add(all_ids[0])

    theme = room['theme']

    spots = []
    for _ in range(len(slots)):
        best = (random.uniform(-35, 35), random.uniform(-35, 35))
        for _ in range(40):
            cx, cz = random.uniform(-40, 40), random.uniform(-40, 40)
            if all((cx - sx) ** 2 + (cz - sz) ** 2 > 64 for sx, sz in spots):
                best = (cx, cz)
                break
        spots.append(best)

    for idx, sl in enumerate(slots):
        sl['role'] = 'tag' if sl['slot_id'] in tag_slot_ids else 'run'
        sl['x'] = spots[idx][0]
        sl['z'] = spots[idx][1]
        sl['facing'] = random.uniform(0, 6.283)

    socketio.emit('match_begin', {
        'code': code,
        'theme': theme,
        'bot_host_sid': room['bot_host_sid'],
        'world_seed': room['world_seed'],
        'skip_roulette': (not room['is_random'] and len(oni_sids) > 0),
        'slots': slots
    }, room=code)

def random_room_watcher(code):
    for _ in range(15):
        socketio.sleep(1)
        room = rooms.get(code)
        if not room or room['status'] != 'lobby':
            return
        if len(room['players']) == 0:
            del rooms[code]
            return
        broadcast_room_state(code)
    room = rooms.get(code)
    if room and room['status'] == 'lobby':
        start_room_match(code)

@app.route('/')
def index():
    return "3D Onigokko Online Server is Running."

@socketio.on('disconnect')
def on_disconnect():
    remove_player_from_room(request.sid, notify=True)

@socketio.on('create_room')
def on_create_room(data):
    sid = request.sid
    remove_player_from_room(sid, notify=True)

    rname = (data.get('room_name') or '').strip()[:16] or '鬼ごっこルーム'
    code = generate_room_code()
    rooms[code] = {
        'code': code,
        'name': rname,
        'is_random': False,
        'host_sid': sid,
        'status': 'lobby',
        'created_at': time.time(),
        'players': {
            sid: {
                'sid': sid,
                'name': (data.get('name') or 'プレイヤー')[:12],
                'skin': data.get('skin') or {},
                'x': random.uniform(-6, 6),
                'y': 0.0,
                'z': random.uniform(-6, 6),
                'facing': 0.0
            }
        },
        'settings': {'oni_count': 1, 'run_count': 11, 'oni_sids': []},
        'bot_host_sid': sid,
        'world_seed': random.randint(1, 999999),
        'theme': random.choice(['city', 'school', 'park'])
    }
    sid_to_room[sid] = code
    join_room(code, sid=sid)
    emit('joined_room', get_room_public_state(rooms[code]))
    broadcast_room_state(code)

@socketio.on('join_custom_room')
def on_join_custom_room(data):
    sid = request.sid
    rname = (data.get('room_name') or '').strip()
    code = (data.get('code') or '').strip()

    room = rooms.get(code)
    if not room or room['is_random'] or room['name'] != rname:
        emit('join_error', {'message': 'サーバーが見つかりません（サーバー名またはアドレスを確認してください）'})
        return
    if room['status'] != 'lobby':
        emit('join_error', {'message': 'このサーバーはすでに試合中です'})
        return
    if len(room['players']) >= 12:
        emit('join_error', {'message': '満員です'})
        return

    remove_player_from_room(sid, notify=True)
    room['players'][sid] = {
        'sid': sid,
        'name': (data.get('name') or 'プレイヤー')[:12],
        'skin': data.get('skin') or {},
        'x': random.uniform(-6, 6),
        'y': 0.0,
        'z': random.uniform(-6, 6),
        'facing': 0.0
    }
    sid_to_room[sid] = code
    join_room(code, sid=sid)
    emit('joined_room', get_room_public_state(room))
    broadcast_room_state(code)

@socketio.on('join_random_room')
def on_join_random_room(data):
    sid = request.sid
    remove_player_from_room(sid, notify=True)

    target_room = None
    for r in rooms.values():
        if r['is_random'] and r['status'] == 'lobby' and len(r['players']) < 12:
            target_room = r
            break

    is_new = False
    if not target_room:
        code = generate_room_code()
        target_room = {
            'code': code,
            'name': f'ランダム対戦_{code}',
            'is_random': True,
            'host_sid': None,
            'status': 'lobby',
            'created_at': time.time(),
            'players': {},
            'settings': {'oni_count': 1, 'run_count': 11, 'oni_sids': []},
            'bot_host_sid': sid,
            'world_seed': random.randint(1, 999999),
            'theme': random.choice(['city', 'school', 'park'])
        }
        rooms[code] = target_room
        is_new = True

    code = target_room['code']
    target_room['players'][sid] = {
        'sid': sid,
        'name': (data.get('name') or 'プレイヤー')[:12],
        'skin': data.get('skin') or {},
        'x': random.uniform(-6, 6),
        'y': 0.0,
        'z': random.uniform(-6, 6),
        'facing': 0.0
    }
    sid_to_room[sid] = code
    join_room(code, sid=sid)
    emit('joined_room', get_room_public_state(target_room))
    broadcast_room_state(code)

    if is_new:
        socketio.start_background_task(random_room_watcher, code)

@socketio.on('leave_current_room')
def on_leave_current_room():
    remove_player_from_room(request.sid, notify=True)

@socketio.on('close_room_by_host')
def on_close_room_by_host():
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code)
    if not room or room['is_random'] or room['host_sid'] != sid:
        return
    socketio.emit('room_closed', {'message': 'ホストがサーバーを終了しました'}, room=code)
    for psid in list(room['players'].keys()):
        sid_to_room.pop(psid, None)
        leave_room(code, sid=psid)
    del rooms[code]

@socketio.on('update_room_settings')
def on_update_room_settings(data):
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code)
    if not room or room['is_random'] or room['host_sid'] != sid or room['status'] != 'lobby':
        return
    room['settings']['oni_count'] = max(1, int(data.get('oni_count', 1)))
    room['settings']['run_count'] = max(1, int(data.get('run_count', 11)))
    room['settings']['oni_sids'] = data.get('oni_sids', [])
    broadcast_room_state(code)

@socketio.on('host_start_match')
def on_host_start_match():
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code)
    if not room or room['is_random'] or room['host_sid'] != sid or room['status'] != 'lobby':
        return
    start_room_match(code)

@socketio.on('lobby_move')
def on_lobby_move(data):
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code)
    if not room or room['status'] != 'lobby' or sid not in room['players']:
        return
    p = room['players'][sid]
    p['x'] = float(data.get('x', p['x']))
    p['y'] = float(data.get('y', p['y']))
    p['z'] = float(data.get('z', p['z']))
    p['facing'] = float(data.get('facing', p['facing']))
    emit('lobby_player_moved', {
        'sid': sid,
        'x': p['x'], 'y': p['y'], 'z': p['z'],
        'facing': p['facing'],
        'moveAmt': float(data.get('moveAmt', 0))
    }, room=code, include_self=False)

@socketio.on('match_ready_world')
def on_match_ready_world():
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code)
    if room:
        room['status'] = 'playing'

@socketio.on('player_sync')
def on_player_sync(data):
    sid = request.sid
    code = sid_to_room.get(sid)
    if not code:
        return
    data['sid'] = sid
    emit('player_sync', data, room=code, include_self=False)

@socketio.on('bots_sync')
def on_bots_sync(data):
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code)
    if not room or room.get('bot_host_sid') != sid:
        return
    emit('bots_sync', data, room=code, include_self=False)

@socketio.on('game_event')
def on_game_event(data):
    sid = request.sid
    code = sid_to_room.get(sid)
    if not code:
        return
    data['from_sid'] = sid
    emit('game_event', data, room=code, include_self=False)

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host='0.0.0.0', port=port)
