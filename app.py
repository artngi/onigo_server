import os
import random
import time
from flask import Flask, request
from flask_socketio import SocketIO, emit, join_room, leave_room

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "oni3d-render-secret")
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="eventlet")

rooms = {}
sid_to_room = {}

THEMES = ["city", "school", "park"]


def generate_room_code():
    while True:
        code = f"{random.randint(0, 999999):06d}"
        if code not in rooms:
            return code


def serialize_room(room):
    players_list = []
    for sid, p in room["players"].items():
        players_list.append({
            "sid": sid,
            "name": p["name"],
            "skin": p["skin"],
            "x": p["x"],
            "y": p["y"],
            "z": p["z"],
            "facing": p["facing"],
            "in_lobby": p.get("in_lobby", True),
        })
    time_left = None
    if room["is_random"] and room["status"] == "lobby":
        elapsed = time.time() - room["created_at"]
        time_left = max(0.0, 15.0 - elapsed)

    has_playing_members = any(not p.get("in_lobby", True) for p in room["players"].values())
    return {
        "code": room["code"],
        "name": room["name"],
        "is_random": room["is_random"],
        "host_sid": room["host_sid"],
        "bot_host_sid": room["bot_host_sid"],
        "status": room["status"],
        "player_count": len(players_list),
        "players": players_list,
        "settings": room["settings"],
        "time_left": time_left,
        "has_playing_members": has_playing_members,
    }


def broadcast_room_state(room):
    socketio.emit("room_state", serialize_room(room), to=room["code"])


def start_match_for_room(room):
    if room["status"] != "lobby":
        return
    if any(not p.get("in_lobby", True) for p in room["players"].values()):
        return

    room["status"] = "playing"
    player_sids = list(room["players"].keys())
    if not player_sids:
        rooms.pop(room["code"], None)
        return

    # ボットAI及び地形作成の担当プレイヤーを選出
    if room["host_sid"] in room["players"]:
        room["bot_host_sid"] = room["host_sid"]
    else:
        room["bot_host_sid"] = player_sids[0]

    oni_count = int(room["settings"].get("oni_count", 1))
    run_count = int(room["settings"].get("run_count", 11))
    if room["is_random"]:
        oni_count = 1
        run_count = 11

    total_slots = max(len(player_sids), oni_count + run_count)
    oni_count = max(1, min(oni_count, total_slots - 1))
    specified_oni_sid = room["settings"].get("oni_sid", "random")
    skip_roulette = (not room["is_random"]) and (specified_oni_sid != "random") and (specified_oni_sid in room["players"])

    slots = []
    for idx, sid in enumerate(player_sids):
        p = room["players"][sid]
        p["in_lobby"] = False
        slots.append({
            "slot_id": f"p_{sid}",
            "sid": sid,
            "name": p["name"],
            "skin": p["skin"],
            "is_bot": False,
            "role": "run",
        })

    bot_num = 1
    while len(slots) < total_slots:
        slots.append({
            "slot_id": f"bot_{bot_num}",
            "sid": None,
            "name": f"ボット{bot_num}",
            "skin": None,
            "is_bot": True,
            "role": "run",
        })
        bot_num += 1

    # 鬼の割り当て（指定がある場合はそのプレイヤーを鬼にし、それ以外は完全ランダムに選出）
    oni_indices = set()
    if skip_roulette:
        for i, s in enumerate(slots):
            if s["sid"] == specified_oni_sid:
                oni_indices.add(i)
                break

    remaining_indices = [i for i in range(len(slots)) if i not in oni_indices]
    need_oni = max(0, oni_count - len(oni_indices))
    if need_oni > 0 and remaining_indices:
        chosen = random.sample(remaining_indices, min(need_oni, len(remaining_indices)))
        for idx in chosen:
            oni_indices.add(idx)

    for i in oni_indices:
        slots[i]["role"] = "tag"

    # スロットの並び順もランダムにシャッフル
    random.shuffle(slots)

    theme = random.choice(THEMES)
    room["match_theme"] = theme
    room["match_slots"] = slots
    room["map_data"] = None

    payload = {
        "code": room["code"],
        "is_random": room["is_random"],
        "theme": theme,
        "bot_host_sid": room["bot_host_sid"],
        "skip_roulette": skip_roulette,
        "map_data": None,
        "slots": slots,
    }
    socketio.emit("match_begin", payload, to=room["code"])
    broadcast_room_state(room)


def random_room_watchdog(code):
    while True:
        socketio.sleep(1.0)
        room = rooms.get(code)
        if not room or not room["is_random"] or room["status"] != "lobby":
            break
        if len(room["players"]) == 0:
            rooms.pop(code, None)
            break
        broadcast_room_state(room)
        if time.time() - room["created_at"] >= 15.0:
            start_match_for_room(room)
            break


def remove_sid_from_room(sid, notify=True):
    code = sid_to_room.pop(sid, None)
    if not code:
        return
    room = rooms.get(code)
    if not room:
        return
    leave_room(code, sid=sid)
    room["players"].pop(sid, None)

    if len(room["players"]) == 0:
        rooms.pop(code, None)
        return

    # ホストが抜けた場合の処理
    if not room["is_random"] and room["host_sid"] == sid:
        if notify:
            socketio.emit("room_closed", {"message": "ホストがサーバーを終了しました"}, to=code)
        for rem_sid in list(room["players"].keys()):
            sid_to_room.pop(rem_sid, None)
            leave_room(code, sid=rem_sid)
        rooms.pop(code, None)
        return

    if room["bot_host_sid"] == sid:
        room["bot_host_sid"] = next(iter(room["players"].keys()))

    if room["settings"].get("oni_sid") == sid:
        room["settings"]["oni_sid"] = "random"

    # 全員がロビーに戻っている場合はステータスを待機状態に戻す
    if room["status"] == "playing" and all(p.get("in_lobby", True) for p in room["players"].values()):
        room["status"] = "lobby"
        room["map_data"] = None

    broadcast_room_state(room)


@app.route("/")
def index():
    return {"status": "ok", "service": "3D Onigokko Render Server", "rooms": len(rooms)}


@socketio.on("disconnect")
def on_disconnect():
    remove_sid_from_room(request.sid)


@socketio.on("create_room")
def on_create_room(data):
    sid = request.sid
    remove_sid_from_room(sid)
    room_name = str(data.get("room_name", "")).strip()[:16] or "鬼ごっこサーバー"
    player_name = str(data.get("name", "")).strip()[:12] or "プレイヤー"
    skin = data.get("skin") or {}

    code = generate_room_code()
    room = {
        "code": code,
        "name": room_name,
        "is_random": False,
        "host_sid": sid,
        "bot_host_sid": sid,
        "status": "lobby",
        "created_at": time.time(),
        "settings": {"oni_count": 1, "run_count": 11, "oni_sid": "random"},
        "players": {
            sid: {
                "name": player_name,
                "skin": skin,
                "x": random.uniform(-4, 4),
                "y": 0.0,
                "z": random.uniform(-4, 4),
                "facing": 0.0,
                "in_lobby": True,
            }
        },
    }
    rooms[code] = room
    sid_to_room[sid] = code
    join_room(code)
    emit("joined_room", serialize_room(room))


@socketio.on("join_custom_room")
def on_join_custom_room(data):
    sid = request.sid
    remove_sid_from_room(sid)
    room_name = str(data.get("room_name", "")).strip()
    code = str(data.get("code", "")).strip()
    player_name = str(data.get("name", "")).strip()[:12] or "プレイヤー"
    skin = data.get("skin") or {}

    room = rooms.get(code)
    if not room or room["is_random"] or room["name"] != room_name:
        emit("join_error", {"message": "サーバー名またはサーバーアドレスが一致しません"})
        return
    if room["status"] != "lobby":
        emit("join_error", {"message": "このサーバーは現在対戦中です"})
        return
    max_cap = int(room["settings"].get("oni_count", 1)) + int(room["settings"].get("run_count", 11))
    if len(room["players"]) >= max_cap:
        emit("join_error", {"message": "サーバーが満員です"})
        return

    room["players"][sid] = {
        "name": player_name,
        "skin": skin,
        "x": random.uniform(-4, 4),
        "y": 0.0,
        "z": random.uniform(-4, 4),
        "facing": 0.0,
        "in_lobby": True,
    }
    sid_to_room[sid] = code
    join_room(code)
    emit("joined_room", serialize_room(room))
    broadcast_room_state(room)


@socketio.on("join_random_room")
def on_join_random_room(data):
    sid = request.sid
    remove_sid_from_room(sid)
    player_name = str(data.get("name", "")).strip()[:12] or "プレイヤー"
    skin = data.get("skin") or {}

    target_room = None
    for r in rooms.values():
        if r["is_random"] and r["status"] == "lobby" and len(r["players"]) < 12:
            if time.time() - r["created_at"] < 14.5:
                target_room = r
                break

    if not target_room:
        code = generate_room_code()
        target_room = {
            "code": code,
            "name": "ランダム対戦",
            "is_random": True,
            "host_sid": None,
            "bot_host_sid": sid,
            "status": "lobby",
            "created_at": time.time(),
            "settings": {"oni_count": 1, "run_count": 11, "oni_sid": "random"},
            "players": {},
        }
        rooms[code] = target_room
        socketio.start_background_task(random_room_watchdog, code)

    code = target_room["code"]
    target_room["players"][sid] = {
        "name": player_name,
        "skin": skin,
        "x": random.uniform(-5, 5),
        "y": 0.0,
        "z": random.uniform(-5, 5),
        "facing": 0.0,
        "in_lobby": True,
    }
    sid_to_room[sid] = code
    join_room(code)
    emit("joined_room", serialize_room(target_room))
    broadcast_room_state(target_room)

    if len(target_room["players"]) >= 12:
        start_match_for_room(target_room)


@socketio.on("leave_current_room")
def on_leave_current_room():
    remove_sid_from_room(request.sid)


@socketio.on("close_room_by_host")
def on_close_room_by_host():
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code) if code else None
    if room and not room["is_random"] and room["host_sid"] == sid:
        remove_sid_from_room(sid, notify=True)


@socketio.on("return_to_room_lobby")
def on_return_to_room_lobby():
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code) if code else None
    if not room or room["is_random"]:
        return
    if sid in room["players"]:
        room["players"][sid]["in_lobby"] = True
        room["players"][sid]["x"] = random.uniform(-4, 4)
        room["players"][sid]["y"] = 0.0
        room["players"][sid]["z"] = random.uniform(-4, 4)
    if all(p.get("in_lobby", True) for p in room["players"].values()):
        room["status"] = "lobby"
        room["map_data"] = None
    broadcast_room_state(room)


@socketio.on("update_room_settings")
def on_update_room_settings(data):
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code) if code else None
    if not room or room["is_random"] or room["host_sid"] != sid:
        return
    oni_count = int(data.get("oni_count", 1))
    run_count = int(data.get("run_count", 11))
    oni_count = max(1, min(11, oni_count))
    run_count = max(1, min(11, run_count))
    if oni_count + run_count > 12:
        run_count = 12 - oni_count
    oni_sid = str(data.get("oni_sid", "random"))
    if oni_sid != "random" and oni_sid not in room["players"]:
        oni_sid = "random"
    room["settings"]["oni_count"] = oni_count
    room["settings"]["run_count"] = run_count
    room["settings"]["oni_sid"] = oni_sid
    broadcast_room_state(room)


@socketio.on("host_start_match")
def on_host_start_match():
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code) if code else None
    if not room or room["is_random"] or room["host_sid"] != sid:
        return
    if any(not p.get("in_lobby", True) for p in room["players"].values()):
        emit("join_error", {"message": "試合中のプレイヤーが全員ロビーに戻るまで開始できません"})
        return
    start_match_for_room(room)


@socketio.on("submit_map_data")
def on_submit_map_data(data):
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code) if code else None
    if not room or room.get("bot_host_sid") != sid:
        return
    map_data = data.get("map_data")
    if not map_data:
        return
    room["map_data"] = map_data
    socketio.emit("match_map_ready", {"map_data": map_data}, to=code)


@socketio.on("lobby_move")
def on_lobby_move(data):
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code) if code else None
    if not room or sid not in room["players"]:
        return
    p = room["players"][sid]
    if not p.get("in_lobby", True):
        return
    p["x"] = float(data.get("x", p["x"]))
    p["y"] = float(data.get("y", p["y"]))
    p["z"] = float(data.get("z", p["z"]))
    p["facing"] = float(data.get("facing", p["facing"]))
    emit(
        "lobby_player_moved",
        {
            "sid": sid,
            "x": p["x"],
            "y": p["y"],
            "z": p["z"],
            "vx": float(data.get("vx", 0.0)),
            "vz": float(data.get("vz", 0.0)),
            "facing": p["facing"],
            "moveAmt": float(data.get("moveAmt", 0.0)),
            "onGround": bool(data.get("onGround", True)),
            "dashT": float(data.get("dashT", 0.0)),
        },
        to=code,
        include_self=False,
    )


@socketio.on("select_skill")
def on_select_skill(data):
    sid = request.sid
    code = sid_to_room.get(sid)
    if not code:
        return
    emit("player_skill_selected", {"sid": sid, "skillId": data.get("skillId")}, to=code, include_self=False)


@socketio.on("player_sync")
def on_player_sync(data):
    sid = request.sid
    code = sid_to_room.get(sid)
    if not code:
        return
    payload = dict(data)
    payload["sid"] = sid
    emit("player_sync", payload, to=code, include_self=False)


@socketio.on("bots_sync")
def on_bots_sync(data):
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code) if code else None
    if not room or room.get("bot_host_sid") != sid:
        return
    emit("bots_sync", data, to=code, include_self=False)


@socketio.on("game_event")
def on_game_event(data):
    sid = request.sid
    code = sid_to_room.get(sid)
    if not code:
        return
    emit("game_event", data, to=code, include_self=False)


@socketio.on("match_finished")
def on_match_finished():
    sid = request.sid
    code = sid_to_room.get(sid)
    room = rooms.get(code) if code else None
    if not room:
        return
    if room["is_random"]:
        remove_sid_from_room(sid, notify=False)
    else:
        if sid in room["players"]:
            room["players"][sid]["in_lobby"] = True
        if all(p.get("in_lobby", True) for p in room["players"].values()):
            room["status"] = "lobby"
            room["map_data"] = None
        broadcast_room_state(room)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host="0.0.0.0", port=port)
