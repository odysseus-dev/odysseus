"""A stand-in for the Node bridge: same protocol, no WhatsApp.

It pairs at once as the account in its arguments, delivers one chat, and stores
nothing. Run as a real process so the tests cover the pipes as well. With
``--by-hand`` it first shows a code and answers what is sent, for a person.
"""
import base64
import json
import os
import sys
import threading
import time

number, contact, contact_number = sys.argv[1:4]
CHAT = f"{contact_number}@s.whatsapp.net"
BY_HAND = "--by-hand" in sys.argv
sent = 0


def emit(**message):
    # One call for the whole line, because an answer comes from another thread.
    sys.stdout.write(json.dumps({"wa": 1, **message}) + "\n")
    sys.stdout.flush()


def answer(text):
    row = {**message(f"R{time.time_ns()}", f"Mock answer to: {text or 'your file'}"), "timestamp": int(time.time())}
    emit(event="messages", messages=[row])


def message(message_id, text, *, from_me=False, media=None):
    return {"id": message_id, "chat": CHAT, "chat_alt": None, "sender": None, "sender_alt": None,
            "from_me": from_me, "name": None if from_me else contact, "timestamp": 1_700_000_000 + len(message_id),
            "text": text, "media": media}


# A library may print whatever it likes, including secrets. None of it is protocol.
print("noise that is not JSON", flush=True)
print(json.dumps({"event": "state", "state": "connected"}), flush=True)
emit(event="ready")
for line in sys.stdin:
    command = json.loads(line)
    if "ack" in command:
        continue
    name, reply = command["command"], command["id"]
    result = {}
    if name == "start":
        if BY_HAND and not command.get("creds"):
            emit(event="qr", qr="Mock code. Nothing to scan, it connects by itself.")
            time.sleep(6)
        emit(event="auth", seq=1, creds=json.dumps({"secret": f"login-of-{number}"}),
             keys=[["session", "one", '"key-material"']])
        emit(event="state", state="connected", me={"id": f"{number}:7@s.whatsapp.net", "name": "Test account"})
        emit(event="chats", chats=[{"id": CHAT, "name": None, "unread": 1}])
        emit(event="contacts", contacts=[{"id": CHAT, "name": contact}])
        attachment = {"kind": "document", "mimetype": "text/html", "filename": "page.html", "size": 30, "raw": "{}"}
        emit(event="messages", history=True, messages=[
            message("A", f"Private words for {number}"), message("AB", "", media=attachment)])
    elif name in {"send_text", "send_media"}:
        sent += 1
        text = command.get("text", command.get("caption", ""))
        media = None
        if name == "send_media":
            media = {"kind": command["kind"], "mimetype": command["mimetype"], "filename": command["filename"],
                     "size": len(base64.b64decode(command["data"])), "raw": "{}"}
        result = {"message": {**message("S" * (sent + 5), text, from_me=True, media=media), "chat": command["to"]}}
        if BY_HAND:
            result["message"].update(id=f"M{time.time_ns()}", timestamp=int(time.time()))
            threading.Timer(2, answer, [text]).start()
    elif name == "download":
        result = {"data": base64.b64encode(b"<script>alert(1)</script>text\n").decode()}
    elif name == "environment":
        result = {"names": sorted(os.environ)}
    emit(reply=reply, ok=True, result=result)
