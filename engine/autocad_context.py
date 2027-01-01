"""Validate LT's passive, per-main-window native context before probing MCP."""
import json
from pathlib import Path
import time

def on_start_tab(frame):
    # Match the active tab only, never a Toolkit window label or DWG basename.
    title = frame.get("title", "").rstrip().casefold()
    return title.endswith(("[開始]", "[开始]", "[start]"))


def read_context(root,frame):
    path=Path(root)/'ipc'/('toolkit-context-'+str(int(frame['hwnd']))+'.json')
    try:
        stamp=path.stat().st_mtime
        if stamp<float(frame['processStart']) or stamp>time.time()+5:raise ValueError('stale context')
        value=json.loads(path.read_text(encoding='utf-8-sig'))
        if value.get('schema')!=1 or int(value.get('hwnd',0))!=int(frame['hwnd']) or value.get('product','').casefold() not in ('acadlt','acad'):raise ValueError('wrong context')
        doc=value.get('document')
        if not isinstance(doc,dict) or not isinstance(doc.get('name'),str) or not isinstance(doc.get('busy'),bool) or not isinstance(doc.get('dirty'),bool):raise ValueError('incomplete context')
        return {'version':value.get('version'),'hwnd':int(frame['hwnd']),'document':doc,'product':'AutoCAD LT' if value.get('product','').casefold()=='acadlt' else 'AutoCAD','guard_protocol':value.get('guard_protocol'),'phase':value.get('phase'),'lt_file_operations':value.get('lt_file_operations'),'window_execute_lisp':value.get('window_execute_lisp'), 'window_ipc':value.get('window_ipc'), 'verified_drawing_open':value.get('verified_drawing_open')}
    except (OSError,ValueError,KeyError,TypeError) as exc:
        raise RuntimeError('AutoCAD LT 自動連線尚未就緒。請先儲存並重新開啟 LT，再按「重新檢查」；不需要輸入 APPLOAD。') from exc


def binding_document(context):
    import hashlib
    doc = context["document"]
    identifier = doc.get("id")
    epoch = int.from_bytes(hashlib.sha256(identifier.encode()).digest()[:7], "big") if identifier else 0
    return {"document_serial": int(doc.get("switch_serial",0)), "document_epoch": epoch,
            "document": doc.get("name"), "documentPath": doc.get("path"), "document_busy": doc.get("busy",True)}
