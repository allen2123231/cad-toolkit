"""Durable window names and explicit conversation handles; no global target.

Only Toolkit-managed connections are bound here. A handle is a routing identity,
not an assertion that an MCP transport represents a Codex chat.
"""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import time
from time import monotonic
import uuid

NAMES = {"rhino": "Rhino", "autocad": "AutoCAD", "inventor": "Inventor"}


class CadBusy(ValueError):
    def __init__(self, message="視窗仍在執行指令，請稍後再試。"):
        super().__init__("CAD_BUSY: " + message)


def active_mail(directory):
    """An interruption protects only its own mail, never a newer request."""
    from autocad_channel import read
    recovery = read(directory / "toolkit-recovery.json")
    key = (recovery or {}).get("request_id")
    pending = read(directory / "pcad-pending.json")
    if pending is not None and (not recovery or pending.get("request_id") != key):
        return True
    return any(not key or p.name != f"autocad_mcp_cmd_{key}.json"
               for p in directory.glob("autocad_mcp_cmd_*.json"))


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS windows (
                  id TEXT PRIMARY KEY, identity TEXT UNIQUE, kind TEXT, name TEXT,
                  live INTEGER, data TEXT);
                CREATE UNIQUE INDEX IF NOT EXISTS live_names ON windows(kind,name COLLATE NOCASE) WHERE live=1;
                CREATE TABLE IF NOT EXISTS requests (
                  id TEXT PRIMARY KEY, label TEXT, state TEXT, created REAL, binding_id TEXT);
                CREATE TABLE IF NOT EXISTS bindings (
                  id TEXT PRIMARY KEY, window_id TEXT, request_id TEXT UNIQUE, label TEXT,
                  active INTEGER, document_serial INTEGER, document_epoch INTEGER,
                  pending TEXT, busy INTEGER DEFAULT 0);
                CREATE UNIQUE INDEX IF NOT EXISTS one_owner ON bindings(window_id) WHERE active=1;
            ''')
            db.execute('BEGIN IMMEDIATE')
            if 'kind' not in {r['name'] for r in db.execute('PRAGMA table_info(requests)')}:
                db.execute("ALTER TABLE requests ADD COLUMN kind TEXT NOT NULL DEFAULT 'rhino'")

            if 'owner_lock' not in {r['name'] for r in db.execute('PRAGMA table_info(requests)')}:
                db.execute("ALTER TABLE requests ADD COLUMN owner_lock TEXT")

            fields = {r["name"] for r in db.execute("PRAGMA table_info(bindings)")}
            if "target_mode" not in fields:
                db.execute("ALTER TABLE bindings ADD COLUMN target_mode TEXT NOT NULL DEFAULT 'manual'")
            if "superseded_by" not in fields:
                db.execute("ALTER TABLE bindings ADD COLUMN superseded_by TEXT")
            db.execute("UPDATE bindings SET pending=NULL WHERE pending IS NOT NULL")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.root / "windows.sqlite3", timeout=10)
        db.row_factory = sqlite3.Row
        try:
            deadline = monotonic() + 3
            while True:
                try:
                    db.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                        raise
                    time.sleep(.02)
            with db:
                yield db
        finally:
            db.close()

    def sync(self, instances):
        """An enumeration is authoritative only for the supplied complete scan."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            identities = [json.dumps([i["kind"], i["pid"], i["processStart"], i["hwnd"], i.get("instance_id")], separators=(",", ":")) for i in instances]
            used = {kind: set() for kind in NAMES}
            for r in db.execute("SELECT kind,name,identity FROM windows"):
                if r["identity"] in identities: used[r["kind"]].add(r["name"].casefold())
            db.execute("UPDATE windows SET live=0")
            assigned = {kind: set() for kind in NAMES}
            for item, identity in zip(instances, identities):
                old = db.execute("SELECT * FROM windows WHERE identity=?", (identity,)).fetchone()
                if old:
                    name = old["name"]
                    if name.casefold() in assigned[item["kind"]]:
                        n = 1
                        while f'{NAMES[item["kind"]]} {n:02}'.casefold() in used[item["kind"]]: n += 1
                        name = f'{NAMES[item["kind"]]} {n:02}'
                        used[item["kind"]].add(name.casefold())
                    assigned[item["kind"]].add(name.casefold())
                    db.execute("UPDATE windows SET live=1,name=?,data=? WHERE id=?", (name, json.dumps(item), old["id"]))
                else:
                    n = 1
                    while f'{NAMES[item["kind"]]} {n:02}'.casefold() in used[item["kind"]]:
                        n += 1
                    name = f'{NAMES[item["kind"]]} {n:02}'
                    used[item["kind"]].add(name.casefold())
                    assigned[item["kind"]].add(name.casefold())
                    db.execute("INSERT INTO windows VALUES (?,?,?,?,1,?)", (uuid.uuid4().hex, identity, item["kind"], name, json.dumps(item)))
            db.execute("UPDATE bindings SET active=0,superseded_by=NULL WHERE window_id IN (SELECT id FROM windows WHERE live=0)")
            db.execute("UPDATE requests SET state='expired' WHERE state='pending' AND created<?", (time.time()-300,))
        return self.windows()

    @staticmethod
    def window(row):
        return {**json.loads(row["data"]), "window_id": row["id"], "display_name": row["name"], "live": bool(row["live"])}

    def windows(self):
        with self.db() as db:
            result = [self.window(r) for r in db.execute("SELECT * FROM windows WHERE live=1 ORDER BY kind,name")]
            owners = {r["window_id"]: dict(r) for r in db.execute("SELECT * FROM bindings WHERE active=1")}
            quarantined = {r[0] for r in db.execute("SELECT window_id FROM bindings WHERE busy=-1")}
        for w in result:
            owner = owners.get(w["window_id"])
            w["quarantined"] = w["window_id"] in quarantined
            w["binding"] = ({k: owner[k] for k in ("id", "label", "busy")} | {"needs_confirmation": bool(owner["pending"])}) if owner else None
        return result

    def rename(self, window_id, name):
        name = name.strip()
        if not name or len(name) > 48 or any(ord(c) < 32 or c in "[]" for c in name):
            raise ValueError("名稱需為 1–48 個字，不能包含中括號或控制字元。")
        with self.db() as db:
            try:
                if not db.execute("UPDATE windows SET name=? WHERE id=? AND live=1", (name, window_id)).rowcount:
                    raise ValueError("這個視窗已關閉。")
            except sqlite3.IntegrityError:
                raise ValueError("同套軟體已有這個視窗名稱，請換一個名稱。") from None

    def request(self, label=None, kind="rhino", owner_lock=None):
        if kind not in ("rhino", "autocad"): raise ValueError("不支援這種視窗綁定。")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            number = db.execute("SELECT count(*) FROM requests").fetchone()[0]+1
            request_id = uuid.uuid4().hex
            label = (str(label).strip()[:48] if label else "") or f"連線 {number:02}"
            db.execute("INSERT INTO requests(id,label,state,created,binding_id,kind,owner_lock) VALUES (?,?,'pending',?,NULL,?,?)", (request_id, label, time.time(), kind, owner_lock))
        return {"request_id": request_id, "label": label, "code": request_id[:6].upper(), "state": "pending", "kind": kind, "message": f"請在 MCP Toolkit 選擇 {NAMES[kind]} 視窗，再用 get_window_binding 查詢本要求。"}

    def request_status(self, request_id):
        with self.db() as db:
            db.execute("UPDATE requests SET state='expired' WHERE state='pending' AND created<?", (time.time()-300,))
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            if not row:
                raise ValueError("找不到這個選窗要求。")
            result = dict(row, request_id=request_id)
            result.pop("owner_lock", None)
        if result["binding_id"]:
            try:
                b = self.binding(result["binding_id"], include_superseded=True)
                result.update(window_name=b["window"]["display_name"], window_id=b["window_id"])
            except ValueError:
                result["state"] = "disconnected"
                result.pop("binding_id", None)
        return result

    @staticmethod
    def eligible(w):
        if not w.get("visible", True) or w.get("quarantined"):
            return False
        if w["kind"] == "rhino":
            return w.get("guard_protocol") == 1 and bool(w.get("instance_id") and w.get("port"))
        return w.get("guard_protocol") in (3, 4) and bool(w.get("document_epoch"))

    def candidates(self, kind, name=None):
        matches = [w for w in self.windows() if w["kind"] == kind and w.get("visible", True)
                   and (name is None or w["display_name"] == name)]
        if name is not None:
            return matches
        # Keep a lone starting frame for an actionable bridge diagnostic.
        return [w for w in matches if self.eligible(w)] or matches

    def bind(self, request_id, window_id, replace_binding_id=None):
        return self.claim_window(window_id, request_id=request_id, replace_binding_id=replace_binding_id)

    def claim_window(self, window_id, *, kind=None, name=None, label=None, owner_lock=None,
                     request_id=None, replace_binding_id=None, reclaim=None, locked=False,
                     preflight=None):
        """Serialize ownership changes with dispatch. Reuse superseded handles only on their original frame."""
        from contextlib import nullcontext
        from rhino_instances import process_start
        import window_scan
        try:
            with nullcontext() if locked else window_lock(self.root, window_id, timeout=.5):
                if preflight:
                    preflight()
                with self.db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    win = db.execute("SELECT * FROM windows WHERE id=? AND live=1", (window_id,)).fetchone()
                    if not win or not self.window(win).get("visible", True) or not window_scan.valid(self.window(win)):
                        raise ValueError("BINDING_DISCONNECTED: 視窗已關閉。")
                    data = self.window(win)
                    if request_id:
                        req = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
                        if not req or req["state"] != "pending" or time.time()-req["created"] > 300:
                            raise ValueError("這個選窗要求已取消或逾時，請重新要求連線。")
                        kind, label = req["kind"], req["label"]
                    if kind not in ("rhino", "autocad") or kind != win["kind"]:
                        raise ValueError("視窗與連線要求的產品不符。")
                    if name is not None and name != win["name"]:
                        raise ValueError("視窗名稱已改變，請重新選取。")
                    if not (request_id or reclaim or name is not None):
                        candidates = [self.window(row) for row in db.execute(
                            "SELECT * FROM windows WHERE live=1 AND kind=? AND NOT EXISTS "
                            "(SELECT 1 FROM bindings WHERE window_id=windows.id AND busy=-1)", (kind,))]
                        if any(w["window_id"] != window_id and self.eligible(w) for w in candidates):
                            raise ValueError("請用 request_window_binding(window_name=...) 指定視窗。")
                    if db.execute("SELECT 1 FROM bindings WHERE window_id=? AND busy=-1", (window_id,)).fetchone():
                        raise CadBusy("先前指令結果未確認。請檢查並儲存文件，再重新開啟 Rhino。")
                    owner = db.execute("SELECT id,busy FROM bindings WHERE window_id=? AND active=1", (window_id,)).fetchone()
                    if replace_binding_id and (not owner or owner["id"] != replace_binding_id):
                        raise ValueError("原連線已改變，請重新檢查後轉交。")
                    if kind == "rhino":
                        if data.get("guard_protocol") != 1 or not data.get("instance_id") or not data.get("port"):
                            raise ValueError("請更新 Rhino MCP 外掛並重新開啟 Rhino。")
                        if owner and owner["busy"] and process_start(owner["busy"]) is not None:
                            raise CadBusy()
                    else:
                        if data.get("guard_protocol") not in (3, 4) or not data.get("document_epoch"):
                            raise ValueError("請先開啟圖面並等待 AutoCAD 橋接就緒。")
                        base = self.root / "ipc"
                        if ((data.get("document_busy") and not preflight) or (owner and owner["busy"])
                                or active_mail(base) or active_mail(base / f'window-{data["hwnd"]}')):
                            raise CadBusy()
                    key = reclaim or uuid.uuid4().hex
                    if owner and owner["id"] != key:
                        db.execute("UPDATE bindings SET active=0,busy=0,superseded_by=? WHERE id=?", (key, owner["id"]))
                    if reclaim:
                        if not db.execute("UPDATE bindings SET active=1,busy=0,superseded_by=NULL "
                                          "WHERE id=? AND window_id=? AND (active=1 OR "
                                          "(superseded_by IS NOT NULL AND target_mode IN ('auto','named')))",
                                          (key, window_id)).rowcount:
                            raise ValueError("BINDING_DISCONNECTED: 連線已解除。")
                    else:
                        mode = "manual" if request_id else "named" if name is not None else "auto"
                        if not request_id:
                            request_id = uuid.uuid4().hex
                            label = (str(label or "").strip() or win["name"])[:48]
                            db.execute("INSERT INTO requests(id,label,created,kind,owner_lock) VALUES (?,?,?,?,?)",
                                       (request_id, label, time.time(), kind, owner_lock))
                        db.execute("INSERT INTO bindings(id,window_id,request_id,label,active,document_serial,"
                                   "document_epoch,target_mode) VALUES (?,?,?,?,1,?,?,?)",
                                   (key, window_id, request_id, label, data.get("document_serial", 0),
                                    data.get("document_epoch", 0), mode))
                        db.execute("UPDATE requests SET state='bound',binding_id=? WHERE id=?", (key, request_id))
                    row = db.execute("SELECT * FROM bindings WHERE id=?", (key,)).fetchone()
                    return {**dict(row), "window": data}
        except TimeoutError as exc:
            raise CadBusy() from exc

    def binding(self, binding_id, *, include_superseded=False):
        with self.db() as db:
            b = db.execute("SELECT * FROM bindings WHERE id=?", (binding_id,)).fetchone()
            w = db.execute("SELECT * FROM windows WHERE id=? AND live=1", (b["window_id"],)).fetchone() if b else None
        if not w or not (b["active"] or (include_superseded and b["superseded_by"]
                                        and b["target_mode"] in ("auto", "named"))):
            raise ValueError("BINDING_DISCONNECTED: 連線已解除或視窗已關閉，請重新選窗。")
        return {**dict(b), "window": self.window(w)}

    def owner_lock(self, binding_id):
        with self.db() as db:
            row = db.execute("SELECT r.owner_lock FROM requests r JOIN bindings b ON b.request_id=r.id "
                             "WHERE b.id=? AND b.active=1 AND r.kind='autocad'", (binding_id,)).fetchone()
            return row[0] if row else None

    def cancel(self, request_id):
        with self.db() as db:
            db.execute("UPDATE requests SET state='cancelled' WHERE id=? AND state='pending'", (request_id,))

    def yield_autocad(self, binding_id):
        """Drop ownership while retaining only an exact-frame route for the next call."""
        try:
            bound = self.binding(binding_id)
            if bound["window"]["kind"] != "autocad" or bound["target_mode"] not in ("auto", "named"):
                return False
            with window_lock(self.root, bound["window_id"], timeout=.2):
                base = self.root / "ipc"
                if active_mail(base) or active_mail(base / f'window-{bound["window"]["hwnd"]}'):
                    return False
                with self.db() as db:
                    # Like an idle transfer, this can only be reclaimed under the window lock.
                    return bool(db.execute("UPDATE bindings SET active=0,superseded_by='idle' "
                                           "WHERE id=? AND active=1 AND busy=0", (binding_id,)).rowcount)
        except (TimeoutError, ValueError, OSError, sqlite3.Error):
            return False

    def release(self, binding_id):
        with self.db() as db:
            db.execute("UPDATE bindings SET active=0,superseded_by=NULL,busy=CASE WHEN busy=-1 THEN -1 ELSE 0 END WHERE id=?", (binding_id,))

    def observe(self, binding_id, context):
        serial, epoch = context.get("document_serial"), context.get("document_epoch")
        if serial is None or epoch is None:
            return
        clock = "document_serial" if context.get("kind") == "autocad" else "document_epoch"
        with self.db() as db:
            db.execute("UPDATE bindings SET document_serial=?,document_epoch=? "
                       f"WHERE id=? AND active=1 AND COALESCE({clock},0)<=?",
                       (serial, epoch, binding_id, context[clock]))

    def panel(self):
        with self.db() as db:
            db.execute("UPDATE requests SET state='expired' WHERE state='pending' AND created<?", (time.time()-300,))
            requests = [dict(r) | {"code": r["id"][:6].upper()} for r in db.execute("SELECT * FROM requests WHERE state='pending' ORDER BY created")]
        return {"requests": requests, "confirmations": [], "windows": self.windows()}


@contextmanager
def window_lock(root, window_id, timeout=30):
    """Process-wide CAD serialization. OS releases this lock on process death."""
    import msvcrt
    if not window_id.isalnum():
        raise ValueError("Invalid window identity")
    folder = Path(root) / "window-locks"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / (window_id+".lock")).open("a+b") as f:
        if not f.tell():
            f.write(b"0"); f.flush()
        f.seek(0)
        deadline = time.monotonic()+timeout
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("視窗仍在執行指令，請稍後再試；此次要求未執行。")
                time.sleep(.05)
        try:
            yield
        finally:
            f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
