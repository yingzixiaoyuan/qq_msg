"""Validated public message bodies and their QQ wire representation."""
import json
from urllib.parse import urlsplit

MEDIA_TYPES = {"image": 1, "video": 2, "voice": 3, "file": 4}


def _fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        raise ValueError("消息字段缺失或包含不支持的字段")


def _text(value, name, maximum, *, empty=False):
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip()):
        raise ValueError(f"{name} 须为 {'0' if empty else '1'}–{maximum} 个字符")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError(f"{name} 含有无效 Unicode 字符") from None
    return value


def _url(value, name, *, https=False, maximum=4096):
    _text(value, name, maximum)
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme in ({"https"} if https else {"http", "https"}) and parsed.hostname
                 and parsed.username is None and parsed.password is None and parsed.port != 0)
    except ValueError:
        valid = False
    if not valid or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError(f"{name} 须为有效的 {'HTTPS' if https else 'HTTP/HTTPS'} URL")
    return value


def _enum(value, choices, name):
    if type(value) is not int or value not in choices:
        raise ValueError(f"{name} 无效")


def _keyboard(keyboard):
    if isinstance(keyboard, dict) and set(keyboard) == {"id"}:
        _text(keyboard["id"], "keyboard.id", 128)
        return
    _fields(keyboard, {"content"})
    _fields(keyboard["content"], {"rows"})
    rows = keyboard["content"]["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 5:
        raise ValueError("keyboard 须包含 1–5 行按钮")
    ids = set()
    for row in rows:
        _fields(row, {"buttons"})
        buttons = row["buttons"]
        if not isinstance(buttons, list) or not 1 <= len(buttons) <= 5:
            raise ValueError("每行须包含 1–5 个按钮")
        for button in buttons:
            _fields(button, {"id", "render_data", "action"}, {"group_id"})
            button_id = _text(button["id"], "button.id", 128)
            if button_id in ids:
                raise ValueError("同一键盘的按钮 id 不得重复")
            ids.add(button_id)
            if "group_id" in button:
                _text(button["group_id"], "group_id", 128)
            render = button["render_data"]
            _fields(render, {"label"}, {"visited_label", "style"})
            _text(render["label"], "label", 10)
            if "visited_label" in render:
                _text(render["visited_label"], "visited_label", 10, empty=True)
            if "style" in render:
                _enum(render["style"], {0, 1, 3, 4}, "style")
            action = button["action"]
            _fields(action, {"type", "data", "permission"}, {"enter", "reply", "anchor", "unsupport_tips", "modal"})
            _enum(action["type"], {0, 1, 2}, "action.type")
            _text(action["data"], "action.data", 4096)
            for name in ("enter", "reply"):
                if name in action and (type(action[name]) is not bool or action["type"] != 2):
                    raise ValueError(f"{name} 须为指令按钮的布尔字段")
            if "anchor" in action:
                _enum(action["anchor"], {1}, "anchor")
                if action["type"] != 2:
                    raise ValueError("anchor 仅用于指令按钮")
            if "unsupport_tips" in action:
                _text(action["unsupport_tips"], "unsupport_tips", 200, empty=True)
            permission = action["permission"]
            _fields(permission, {"type"}, {"specify_user_ids"})
            _enum(permission["type"], {0, 1, 2}, "permission.type")
            users = permission.get("specify_user_ids", [])
            if not isinstance(users, list) or len(users) > 100 or (permission["type"] == 0 and not users):
                raise ValueError("指定用户权限须提供 specify_user_ids 数组")
            for user in users:
                _text(user, "specify_user_ids", 128)
            if "modal" in action:
                modal = action["modal"]
                _fields(modal, {"content"}, {"confirm_text", "cancel_text"})
                _text(modal["content"], "modal.content", 40, empty=True)
                if "://" in modal["content"] or "www." in modal["content"]:
                    raise ValueError("modal.content 不能包含 URL")
                for name in ("confirm_text", "cancel_text"):
                    if name in modal:
                        _text(modal[name], name, 4, empty=True)


def normalize_message(body: dict) -> dict:
    """Plain text deliberately keeps the v1 hash representation ({text: ...})."""
    if not isinstance(body, dict):
        raise ValueError("消息须为 JSON 对象")
    kind = body.get("type", "text")
    if not isinstance(kind, str):
        raise ValueError("type 须为字符串")
    common = {"type", "keyboard"}
    if kind in {"text", "markdown"}:
        _fields(body, {"text"}, common | ({"force_verify_image_resource"} if kind == "markdown" else set()))
        _text(body["text"], "text", 2000 if kind == "text" else 16000)
        if "force_verify_image_resource" in body and type(body["force_verify_image_resource"]) is not bool:
            raise ValueError("force_verify_image_resource 须为布尔值")
    elif kind in MEDIA_TYPES:
        _fields(body, {"type", "url"}, common | {"text", "filename"})
        _url(body["url"], "url")
        if "text" in body:
            _text(body["text"], "text", 2000)
        if "filename" in body:
            name = _text(body["filename"], "filename", 255)
            if not name.isprintable() or "/" in name or "\\" in name or name in {".", ".."}:
                raise ValueError("filename 须为文件名，不能包含路径")
    elif kind == "card":
        _fields(body, {"type", "title", "description", "url", "image_url"}, common)
        _text(body["title"], "title", 50)
        _text(body["description"], "description", 200)
        _url(body["url"], "url", https=True, maximum=1024)
        _url(body["image_url"], "image_url", https=True, maximum=1024)
    else:
        raise ValueError("type 支持 text、markdown、image、voice、video、file、card")
    if "keyboard" in body:
        _keyboard(body["keyboard"])
    result = json.loads(json.dumps(body, ensure_ascii=False))
    if kind == "text":
        result.pop("type", None)
    return result


def message_body(value: str | dict) -> dict:
    return {"text": value} if isinstance(value, str) else value


def qq_payload(body: dict, *, file_info: str | None = None) -> dict:
    kind = body.get("type", "text")
    if kind == "text":
        result = {"msg_type": 0, "content": body["text"]}
    elif kind == "markdown":
        markdown = {"content": body["text"]}
        if "force_verify_image_resource" in body:
            markdown["force_verify_image_resource"] = body["force_verify_image_resource"]
        result = {"msg_type": 2, "markdown": markdown}
    elif kind == "card":
        result = {"msg_type": 8, "card": {"type": "tuwen", "content": {
            "title": body["title"], "description": body["description"],
            "url": body["url"], "pic_url": body["image_url"],
        }}}
    elif kind in MEDIA_TYPES and file_info:
        result = {"msg_type": 7, "media": {"file_info": file_info}}
        if "text" in body:
            result["content"] = body["text"]
    else:
        raise ValueError("media upload required")
    if "keyboard" in body:
        result["keyboard"] = body["keyboard"]
    return result
