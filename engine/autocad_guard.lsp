;;; Fenced execution, loaded AFTER the pinned dispatcher's command whitelist.
;;; Reactor callbacks only observe; commands execute from this explicit entry.
(defun mcp-toolkit-result-json (request-id ok-flag payload error-msg)
  (if ok-flag
    (strcat "{\"request_id\":\"" request-id "\",\"ok\":true,\"payload\":" payload "}")
    (strcat "{\"request_id\":\"" request-id "\",\"ok\":false,\"error\":\""
            (mcp-escape-string error-msg) "\"}")))

(defun mcp-write-result (filepath request-id ok-flag payload error-msg / body tmp-path fp written closed)
  ;; Serialize before opening the temporary file. Even a formatter error must
  ;; have a complete ASCII response that the client can inspect.
  (setq body (vl-catch-all-apply 'mcp-toolkit-result-json
               (list request-id ok-flag payload error-msg)))
  (if (vl-catch-all-error-p body)
    (setq body (strcat "{\"request_id\":\"" request-id
      "\",\"ok\":false,\"error\":\"NATIVE_RESULT_SERIALIZATION_FAILED\"}")))
  (setq tmp-path (strcat filepath ".tmp") fp (open tmp-path "w"))
  (if fp
    (progn
      (setq written (vl-catch-all-apply 'write-line (list body fp))
            closed (vl-catch-all-apply 'close (list fp)))
      (and (not (vl-catch-all-error-p written))
           (not (vl-catch-all-error-p closed))
           (vl-file-rename tmp-path filepath)))))

(defun mcp-toolkit-receipt-write (request-id phase extra / file fp)
  (setq file (strcat *mcp-ipc-dir* "toolkit-receipt-" request-id ".json"))
  (if (setq fp (open (strcat file ".tmp") "w"))
    (progn
      (write-line (strcat "{\"request_id\":\"" request-id "\",\"phase\":\"" phase
        "\",\"document_id\":\"" *mcp-toolkit-document-id* "\"" extra "}") fp)
      (close fp) (if (findfile file) (vl-file-delete file))
      (vl-file-rename (strcat file ".tmp") file))))

(defun mcp-toolkit-phase-write (request-id phase)
  (setq *mcp-toolkit-phase* phase)
  (mcp-toolkit-receipt-write request-id phase "")
  (vl-catch-all-apply 'mcp-toolkit-context-write nil))

(defun mcp-toolkit-open-file (path / docs doc existing)
  (setq docs (vla-get-Documents (vlax-get-acad-object)))
  (vlax-for doc docs
    (if (= (strcase (vla-get-FullName doc)) (strcase path)) (setq existing doc)))
  (if (not existing) (setq existing (vla-Open docs path)))
  (if (= (strcase (vla-get-FullName existing)) (strcase path)) (vla-get-HWND existing)))

(defun mcp-toolkit-write-opened (request-id result scheduled / path fp)
  ;; This separate acknowledgement avoids replacing the opening-phase receipt.
  (setq path (strcat *mcp-ipc-dir* "toolkit-opened-" request-id ".json"))
  (if (setq fp (open (strcat path ".tmp") "w"))
    (progn
      (write-line (strcat "{\"request_id\":\"" request-id
        "\",\"phase\":\"opened_document\",\"document_id\":\"" *mcp-toolkit-document-id*
        "\",\"document_hwnd\":" (vl-princ-to-string result)
        (if (eq scheduled 1) ",\"native_activation\":true" "") "}") fp)
      (close fp)
      (vl-file-rename (strcat path ".tmp") path))))

(defun mcp-toolkit-open (text request-id result-file / path result pending scheduled)
  (setq path (mcp-json-get-string text "path"))
  (if (not (and path (findfile path)))
    (mcp-write-result result-file request-id nil nil "DRAWING_FILE_NOT_FOUND")
    (progn
      ;; A new drawing can briefly activate during Open, then AutoCAD may return to
      ;; this LISP's drawing. Report the exact native handle after Open returns.
      (mcp-toolkit-phase-write request-id "opening_document")
      (if (and (= (strcase (getvar "PROGRAM")) "ACAD")
               (car (atoms-family 1 '("MCP-TOOLKIT-SCHEDULE-DRAWING-ACTIVATION"))))
        (setq scheduled (vl-catch-all-apply 'mcp-toolkit-schedule-drawing-activation (list *mcp-ipc-dir* request-id))))
      (setq result (vl-catch-all-apply 'mcp-toolkit-open-file
                    (list (vl-string-translate "/" "\\" path))))
      (setq *mcp-toolkit-phase* "idle"
            pending (findfile (strcat *mcp-ipc-dir* "pcad-pending.json")))
      (if (and pending
               (= request-id (mcp-json-get-string (mcp-read-file-lines pending) "request_id")))
        (cond
          ((vl-catch-all-error-p result)
            (mcp-write-result result-file request-id nil nil (vl-catch-all-error-message result)))
          ((and (numberp result) (> result 0))
            (if (not (mcp-toolkit-write-opened request-id result scheduled))
              (mcp-toolkit-phase-write request-id "result_write_failed")))
          (T (mcp-write-result result-file request-id nil nil "DRAWING_OPEN_NOT_VERIFIED"))))
      (vl-catch-all-apply 'mcp-toolkit-context-write nil))))

(defun mcp-toolkit-lt-save-as (text / path app doc file-type)
  (setq path (vl-string-translate "/" "\\" (mcp-json-get-string text "path"))
        app (vlax-get-acad-object) doc (vla-get-ActiveDocument app))
  (cond
    ((= (strcase path) (strcase (vla-get-FullName doc)))
      (vla-Save doc)
      (cons T (strcat "\"saved to: " (mcp-escape-string path) "\"")))
    ((findfile path) (cons nil "DRAWING_SAVE_TARGET_EXISTS"))
    (T
      (setq file-type (vla-get-SaveAsType (vla-get-OpenSave (vla-get-Preferences app))))
      (vla-SaveAs doc path file-type)
      (if (and (findfile path) (= (strcase path) (strcase (vla-get-FullName doc))))
        (cons T (strcat "\"saved to: " (mcp-escape-string path) "\""))
        (cons nil "DRAWING_SAVE_NOT_VERIFIED")))))

(defun mcp-toolkit-dispatch-command (cmd text / path)
  (if (and (= (strcase (getvar "PROGRAM")) "ACADLT") (= cmd "drawing-save")
           (setq path (mcp-json-get-string text "path")) (> (strlen path) 0))
    (mcp-toolkit-lt-save-as text)
    (mcp-dispatch-command cmd text)))

(defun mcp-toolkit-locked-shape (cmd text layer / before a b kind radius)
  ;; COMMAND-S finishes in a temporary processor and cannot wait for manual input.
  (setq before (entlast))
  (if layer (setvar "CLAYER" layer))
  (if (= cmd "create-circle")
    (progn
      (setq kind "CIRCLE" radius (mcp-json-get-number text "radius"))
      (if (and (numberp radius) (> radius 0))
        (command-s "_.CIRCLE" "_non" (list (mcp-json-get-number text "cx") (mcp-json-get-number text "cy") 0.0) radius)))
    (progn
      (setq a (list (mcp-json-get-number text "x1") (mcp-json-get-number text "y1") 0.0)
            b (list (mcp-json-get-number text "x2") (mcp-json-get-number text "y2") 0.0))
      (if (= cmd "create-line")
        (progn (setq kind "LINE") (command-s "_.LINE" "_non" a "_non" b ""))
        (progn (setq kind "LWPOLYLINE") (command-s "_.RECTANG" "_non" a "_non" b)))))
  (if (and (entlast) (not (equal before (entlast))) (= kind (cdr (assoc 0 (entget (entlast))))))
    (cons T (strcat "{\"entity_type\":\"" kind "\",\"handle\":\"" (cdr (assoc 5 (entget (entlast)))) "\"}"))
    (cons nil "CAD_SHAPE_NOT_CREATED")))

(defun mcp-toolkit-dispatch-with-input-lock (cmd text request-id / layer locked result)
  (setq layer (mcp-json-get-string text "layer"))
  ;; Only dispatchers that finish without an interactive prompt are eligible.
  ;; Polyline and arc creation must not invoke a layer-creation command.
  (cond
    ((or (/= (strcase (getvar "PROGRAM")) "ACAD")
         (and layer (not (tblsearch "LAYER" layer))))
      (vl-catch-all-apply 'mcp-toolkit-dispatch-command (list cmd text)))
    ((and (= cmd "create-polyline") (car (atoms-family 1 '("MCP-TOOLKIT-WRITE-POLYLINE"))))
      (setq result (vl-catch-all-apply 'mcp-toolkit-write-polyline (list *mcp-ipc-dir* request-id)))
      (if (and (= (type result) 'STR) (/= result "")) (cons T result)
        (cons nil "CAD_POLYLINE_NOT_COMMITTED")))
    ((member cmd '("create-arc" "entity-erase" "create-line" "create-circle" "create-rectangle"))
      (setq locked (vl-catch-all-apply 'mcp-toolkit-input-lock-begin (list *mcp-ipc-dir* request-id)))
      (if (eq locked 1)
        (progn
          (setq result
            (if (member cmd '("create-line" "create-circle" "create-rectangle"))
              (vl-catch-all-apply 'mcp-toolkit-locked-shape (list cmd text layer))
              (vl-catch-all-apply 'mcp-toolkit-dispatch-command (list cmd text))))
          (vl-catch-all-apply 'mcp-toolkit-input-lock-end (list request-id))
          result)
        (cons nil "CAD_INPUT_LOCK_NOT_ACQUIRED")))
    (T (vl-catch-all-apply 'mcp-toolkit-dispatch-command (list cmd text)))))

(defun c:mcp-dispatch (/ files file text request-id cmd result result-file old-osmode old-cmdecho old-filedia old-cmddia)
  (setq files (vl-directory-files *mcp-ipc-dir* "autocad_mcp_cmd_*.json" 1))
  ;; Never choose arbitrarily among competing/legacy mailboxes.
  (if (= (length files) 1)
    (progn
      (setq file (strcat *mcp-ipc-dir* (car files)) text (mcp-read-file-lines file))
      (setq request-id (mcp-json-get-string text "request_id") cmd (mcp-json-get-string text "command"))
      (if (and request-id cmd)
        (progn
          (setq result-file (strcat *mcp-ipc-dir* "autocad_mcp_result_" request-id ".json"))
          (cond
            ((findfile (strcat *mcp-ipc-dir* "toolkit-revoked-" request-id ".json"))
              (vl-file-delete file)
              (mcp-write-result result-file request-id nil nil "REVOKED_REQUEST_NOT_EXECUTED"))
            ((findfile (strcat *mcp-ipc-dir* "toolkit-recovery.json"))
              (vl-file-delete file)
              (mcp-write-result result-file request-id nil nil "RECOVERY_BARRIER_NOT_EXECUTED"))
            ((or (/= (mcp-json-get-number text "toolkit_protocol") 2)
                 (/= (mcp-json-get-number text "toolkit_hwnd") (vla-get-HWND (vlax-get-acad-object)))
                 (/= (mcp-json-get-string text "toolkit_document") *mcp-toolkit-document-id*))
              (vl-file-delete file)
              (mcp-write-result result-file request-id nil nil "TARGET_DOCUMENT_CHANGED_NOT_EXECUTED"))
            ((or *mcp-toolkit-native-busy* (> (getvar "CMDACTIVE") 0))
              (vl-file-delete file)
              (mcp-write-result result-file request-id nil nil "CAD_BUSY_NOT_EXECUTED"))
            ((= cmd "drawing-open")
              (vl-file-delete file)
              (mcp-toolkit-open text request-id result-file))
            (T
              (vl-file-delete file)
              (mcp-toolkit-phase-write request-id "claimed")
              (setq old-osmode (getvar "OSMODE") old-cmdecho (getvar "CMDECHO")
                    old-filedia (getvar "FILEDIA") old-cmddia (getvar "CMDDIA"))
              (setvar "OSMODE" 0) (setvar "CMDECHO" 0)
              (mcp-toolkit-phase-write request-id "executing")
              (setq result (mcp-toolkit-dispatch-with-input-lock cmd text request-id))
              ;; No ESC, retries, or implicit completion of interactive commands.
              (setvar "OSMODE" old-osmode) (setvar "CMDECHO" old-cmdecho)
              (if (/= (getvar "FILEDIA") old-filedia) (setvar "FILEDIA" old-filedia))
              (if (/= (getvar "CMDDIA") old-cmddia) (setvar "CMDDIA" old-cmddia))
              (if (vl-catch-all-error-p result) (setq result (cons nil (vl-catch-all-error-message result))))
              (if (= 1 (logand 1 (getvar "CMDACTIVE")))
                ;; The operation left an interactive prompt. Its modifications
                ;; are uncertain: do not claim completion or send ESC for it.
                (mcp-toolkit-phase-write request-id "waiting_input")
                (progn
                  (setq result (vl-catch-all-apply 'mcp-write-result
                    (if (car result)
                      (list result-file request-id T (cdr result) nil)
                      (list result-file request-id nil nil (cdr result)))))
                  (mcp-toolkit-phase-write request-id
                    (if (or (vl-catch-all-error-p result) (not result))
                      "result_write_failed" "completed"))
                  (setq *mcp-toolkit-phase* "idle")
                  (vl-catch-all-apply 'mcp-toolkit-context-write nil)))))))))
  (princ))

;;; Native recovery is a maintenance entry, never a dispatcher for drawing code.
(defun mcp-toolkit-valid-key (key / i valid char)
  (setq valid (and key (> (strlen key) 0) (<= (strlen key) 80)) i 1)
  (while (and valid (<= i (strlen key)))
    (setq char (ascii (substr key i 1)))
    (if (not (or (and (>= char 48) (<= char 57)) (and (>= char 65) (<= char 90))
                 (and (>= char 97) (<= char 122)) (= char 45) (= char 95))) (setq valid nil))
    (setq i (1+ i)))
  valid)
;;; Check inactive documents too: a command may be suspended in another tab.
;;; An unavailable document API fails closed (including unsupported LT builds).
(defun mcp-toolkit-all-documents-idle (/ docs result idle doc value active)
  (setq idle T
        result (vl-catch-all-apply 'vla-get-Documents (list (vlax-get-acad-object))))
  (if (vl-catch-all-error-p result) (setq idle nil)
    (progn
      (setq docs result)
      (vlax-for doc docs
        (setq value (vl-catch-all-apply 'vla-GetVariable (list doc "CMDACTIVE")))
        (if (vl-catch-all-error-p value) (setq idle nil)
          (progn
            (if (= (type value) 'VARIANT) (setq value (vlax-variant-value value)))
            ;; COM sees our maintenance LISP as bit 32 in the active document.
            ;; Ignore ONLY that bit there; suspended LISP in another tab blocks.
            (setq active (vl-catch-all-apply 'vla-get-Active (list doc)))
            (if (and (eq active :vlax-true) (numberp value)) (setq value (logand value 223)))
            (if (or (not (numberp value)) (/= value 0)) (setq idle nil)))))))
  idle)
(defun c:mcp-recover (/ files file text request-id old-key result-file recovery revoked fp payload application-idle initial-serial)
  (setq initial-serial (vl-bb-ref 'mcp-toolkit-switch-serial))
  (setq files (vl-directory-files *mcp-ipc-dir* "autocad_mcp_recover_*.json" 1))
  (if (= (length files) 1)
    (progn
      (setq file (strcat *mcp-ipc-dir* (car files)) text (mcp-read-file-lines file)
            request-id (mcp-json-get-string text "request_id") old-key (mcp-json-get-string text "fence_request_id"))
      (if (and (mcp-toolkit-valid-key request-id) (mcp-toolkit-valid-key old-key))
        (progn
          (setq result-file (strcat *mcp-ipc-dir* "autocad_mcp_result_" request-id ".json")
                recovery (strcat *mcp-ipc-dir* "toolkit-recovery.json"))
          (vl-file-delete file)
          (cond
            ((or (not (findfile recovery)) (/= old-key (mcp-json-get-string (mcp-read-file-lines recovery) "request_id")))
              (mcp-write-result result-file request-id nil nil "RECOVERY_TARGET_CHANGED"))
            ((or (/= (mcp-json-get-number text "toolkit_protocol") 4)
                 (/= (mcp-json-get-number text "toolkit_hwnd") (vla-get-HWND (vlax-get-acad-object)))
                 (/= (mcp-json-get-string text "toolkit_document") *mcp-toolkit-document-id*))
              (mcp-write-result result-file request-id nil nil "TARGET_DOCUMENT_CHANGED_NOT_EXECUTED"))
            ((or *mcp-toolkit-native-busy* (> (getvar "CMDACTIVE") 0))
              (mcp-write-result result-file request-id nil nil "CAD_BUSY_NOT_EXECUTED"))
            ((and (eq (mcp-json-get-number text "require_application_idle") 1)
                  (not (eq (mcp-json-get-number text "expected_switch_serial") initial-serial)))
              (mcp-write-result result-file request-id nil nil "RECOVERY_TARGET_CHANGED"))
            ((and (eq (mcp-json-get-number text "require_application_idle") 1)
                  (not (setq application-idle (mcp-toolkit-all-documents-idle))))
              (mcp-write-result result-file request-id nil nil "RECOVERY_DOCUMENT_BUSY_OR_UNVERIFIED"))
            (T
              (setq revoked (strcat *mcp-ipc-dir* "toolkit-revoked-" old-key ".json")
                    payload (strcat "{\"request_id\":\"" old-key "\",\"probe_id\":\"" request-id "\"}"))
              (if (setq fp (open (strcat revoked ".tmp") "w"))
                (progn
                  (write-line payload fp) (close fp)
                  (if (findfile revoked) (vl-file-delete revoked))
                  (if (vl-file-rename (strcat revoked ".tmp") revoked)
                    (mcp-write-result result-file request-id T
                      (strcat "{\"fenced_request_id\":\"" old-key "\",\"document_id\":\"" *mcp-toolkit-document-id* "\",\"probe_id\":\"" request-id "\",\"application_idle\":" (if application-idle "true" "false") ",\"initial_switch_serial\":" (itoa initial-serial) ",\"verified_switch_serial\":" (itoa (vl-bb-ref 'mcp-toolkit-switch-serial)) "}") nil)
                    (mcp-write-result result-file request-id nil nil "RECOVERY_FENCE_WRITE_FAILED")))
                (mcp-write-result result-file request-id nil nil "RECOVERY_FENCE_WRITE_FAILED"))))))))
  (princ))
(princ)

;;; Separate entry and inbox: never touches write mail or changes drawing vars.
;;; A delayed read notification cannot accidentally dispatch abandoned writes.
(defun c:mcp-read (/ files file text request-id cmd result result-file)
  (setq files (vl-directory-files *mcp-ipc-dir* "autocad_mcp_read_*.json" 1))
  (if (= (length files) 1)
    (progn
      (setq file (strcat *mcp-ipc-dir* (car files)) text (mcp-read-file-lines file)
            request-id (mcp-json-get-string text "request_id") cmd (mcp-json-get-string text "command"))
      (if (and request-id cmd)
        (progn
          (setq result-file (strcat *mcp-ipc-dir* "autocad_mcp_result_" request-id ".json"))
          (vl-file-delete file)
          (cond
            ((not (member cmd '("ping" "drawing-info" "drawing-get-variables" "entity-count" "entity-list" "entity-get" "layer-list" "block-list" "block-get-attributes")))
              (mcp-write-result result-file request-id nil nil "READ_OPERATION_NOT_ALLOWED"))
            ((or (/= (mcp-json-get-number text "toolkit_protocol") 3)
                 (/= (mcp-json-get-number text "toolkit_hwnd") (vla-get-HWND (vlax-get-acad-object)))
                 (/= (mcp-json-get-string text "toolkit_document") *mcp-toolkit-document-id*))
              (mcp-write-result result-file request-id nil nil "TARGET_DOCUMENT_CHANGED_NOT_EXECUTED"))
            ((or *mcp-toolkit-native-busy* (> (getvar "CMDACTIVE") 0))
              (mcp-write-result result-file request-id nil nil "CAD_BUSY_NOT_EXECUTED"))
            (T
              (setq result (vl-catch-all-apply 'mcp-dispatch-command (list cmd text)))
              (if (vl-catch-all-error-p result) (setq result (cons nil (vl-catch-all-error-message result))))
              (if (car result)
                (mcp-write-result result-file request-id T (cdr result) nil)
                (mcp-write-result result-file request-id nil nil (cdr result)))))))))
  (princ))
