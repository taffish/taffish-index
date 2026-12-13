#!/usr/bin/env sbcl --script

(require :asdf)
(let* ((directory (uiop:pathname-directory-pathname *load-pathname*))
       (root (uiop:pathname-parent-directory-pathname directory)))
  (dolist (path '("src/package.lisp" "src/util.lisp" "src/concurrency.lisp"
                  "src/json.lisp" "src/toml.lisp" "src/project.lisp"
                  "src/github.lisp" "src/index.lisp"))
    (load (merge-pathnames path root))))

(in-package :taffish.index)

(defvar *checks* 0)
(defvar *failures* 0)

(defun check (condition description)
  (incf *checks*)
  (unless condition (incf *failures*))
  (format t "~A ~D - ~A~%" (if condition "ok" "not ok") *checks* description))

(defmacro with-functions (bindings &body body)
  (let ((saved (mapcar (lambda (_) (declare (ignore _)) (gensym "SAVED")) bindings)))
    `(let ,(loop for (name) in bindings for old in saved
                 collect `(,old (symbol-function ',name)))
       (unwind-protect
            (progn
              (setf ,@(loop for (name function) in bindings
                            append `((symbol-function ',name) ,function)))
              ,@body)
         (setf ,@(loop for (name) in bindings for old in saved
                       append `((symbol-function ',name) ,old)))))))

(defun release-fixture (tag &key (draft :false) (pre :false)
                                     (published "2026-10-02T00:00:00Z"))
  (json-object (cons "tag_name" tag) (cons "draft" draft)
               (cons "prerelease" pre) (cons "published_at" published)
               (cons "created_at" "2026-10-01T00:00:00Z")))

(defun metadata-fixture (releases latest status &key latest-error)
  (let ((list-calls 0) (latest-calls 0))
    (with-functions
        ((github-list-releases
          (lambda (_) (declare (ignore _)) (incf list-calls) releases))
         (github-api-json-status
          (lambda (_)
            (declare (ignore _))
            (incf latest-calls)
            (when latest-error (error "fixture transport error"))
            (values latest status))))
      (multiple-value-bind (times policy warning)
          (github-release-time-map "taffish/fixture")
        (check (= list-calls 1) "release list fetched only once")
        (check (= latest-calls 1) "Latest fetched only once")
        (values times policy warning)))))

(let* ((latest (release-fixture "v2.0.0-a.7.10-r1"))
       (pre (release-fixture "v9.0.0-r1" :pre t))
       (draft (release-fixture "v10.0.0-r1" :draft t))
       (old (release-fixture "v2.0.0-a.7.3-r1" :published :null)))
  (multiple-value-bind (times policy warning)
      (metadata-fixture (list pre old draft latest) latest 200)
    (check (equal "latest" (json-ref policy "status")) "explicit Latest is available")
    (check (equal "v2.0.0-a.7.10-r1" (json-ref policy "latest_tag"))
           "Latest keeps publisher choice despite lexical order")
    (check (equal "stable" (json-ref (json-ref policy "releases") "v2.0.0-a.7.10-r1"))
           "alphabetic upstream version is stable when GitHub says stable")
    (check (equal "prerelease" (json-ref (json-ref policy "releases") "v9.0.0-r1"))
           "explicit prerelease preserved")
    (check (equal "draft" (json-ref (json-ref policy "releases") "v10.0.0-r1"))
           "explicit draft preserved")
    (check (equal "2026-10-01T00:00:00Z"
                  (plist-ref (gethash "v2.0.0-a.7.3-r1" times) :published-at))
           "JSON null published_at falls back to created_at")
    (check (null warning) "valid metadata has no warning")))

(multiple-value-bind (_ policy warning) (metadata-fixture nil nil 404)
  (declare (ignore _))
  (check (equal "none" (json-ref policy "status")) "404 plus successful empty list means no Latest")
  (check (equal "available" (json-ref policy "release_status")) "empty list remains available")
  (check (null warning) "no Latest is not an API error"))

(dolist (status '(403 429 500 503))
  (multiple-value-bind (_ policy warning)
      (metadata-fixture (list (release-fixture "v1-r1" :pre t)) nil status)
    (declare (ignore _))
    (check (equal "unavailable" (json-ref policy "status"))
           (format nil "HTTP ~A does not mean no Latest" status))
    (check warning "API failure is diagnostic")
    (check (equal "prerelease" (json-ref (json-ref policy "releases") "v1-r1"))
           "Latest HTTP failure retains known prereleases")))

(multiple-value-bind (_ policy warning)
    (metadata-fixture nil nil nil :latest-error t)
  (declare (ignore _))
  (check (equal "unavailable" (json-ref policy "status")) "transport failure does not mean no Latest")
  (check warning "transport failure has warning"))

(dolist (bad-value '(nil :null "false" 0))
  (let ((bad (release-fixture "v1-r1" :pre bad-value)))
    (multiple-value-bind (_ policy warning) (metadata-fixture (list bad) bad 200)
      (declare (ignore _))
      (check (equal "unavailable" (json-ref policy "status"))
             "missing or invalid boolean cannot establish Latest")
      (check (equal "unknown" (json-ref (json-ref policy "releases") "v1-r1"))
             "invalid boolean remains unknown")
      (check warning "unknown Latest metadata is diagnostic"))))

(let ((stable (release-fixture "v1-r1"))
      (pre (release-fixture "v1-r1" :pre t)))
  (dolist (pair (list (list stable pre) (list pre stable)))
    (multiple-value-bind (_ policy warning)
        (metadata-fixture (list (first pair)) (second pair) 200)
      (declare (ignore _))
      (check (equal "unavailable" (json-ref policy "status")) "contradictory snapshots fail closed")
      (check (equal "prerelease" (json-ref (json-ref policy "releases") "v1-r1"))
             "contradiction cannot erase prerelease exclusion")
      (check warning "contradiction has warning"))))

(multiple-value-bind (_ policy warning)
    (metadata-fixture nil (release-fixture "v1-r1") 200)
  (declare (ignore _))
  (check (equal "unavailable" (json-ref policy "status")) "Latest absent from list fails closed")
  (check warning "missing list identity has warning"))

(multiple-value-bind (_ policy warning)
    (metadata-fixture (list (json-object (cons "prerelease" t))) nil 404)
  (declare (ignore _))
  (check (equal "unavailable" (json-ref policy "status")) "malformed list plus 404 is unavailable")
  (check (equal "unavailable" (json-ref policy "release_status")) "malformed list is not a complete channel map")
  (check warning "malformed list has warning"))

(let ((stable (release-fixture "v1-r1")))
  (multiple-value-bind (_ policy warning)
      (metadata-fixture (list stable (release-fixture "v2-r1" :draft :null)) stable 200)
    (declare (ignore _))
    (check (equal "latest" (json-ref policy "status")) "known valid Latest survives unrelated unknown channel")
    (check (equal "unknown" (json-ref (json-ref policy "releases") "v2-r1")) "mixed metadata preserves unknown exclusion")
    (check warning "mixed unknown metadata produces warning")))

;;; Exercise the real HTTP-status parser without a network request.
(dolist (fixture (list (list (format nil "{\"tag_name\":\"v1-r1\"}~%200") 0 200)
                      (list (format nil "{\"message\":\"Not Found\"}~%404") 0 404)
                      (list (format nil "not JSON~%503") 0 503)))
  (with-functions
      ((run-program-string
        (lambda (program args &key ignore-error-status)
          (declare (ignore ignore-error-status))
          (check (equal program "curl") "HTTP helper uses curl")
          (check (not (member "--fail" args :test #'string=)) "HTTP helper retains non-200 status")
          (values (first fixture) "" (second fixture)))))
    (multiple-value-bind (json status) (github-api-json-status "/repos/taffish/fixture/releases/latest")
      (check (= (third fixture) status) "HTTP helper decodes final HTTP status")
      (check (if (= status 200) (json-object-p json) (null json)) "only success body must parse as JSON"))))

(dolist (fixture (list (list (format nil "~%000") 6)
                      (list "invalid status" 0)
                      (list (format nil "invalid JSON~%200") 0)))
  (with-functions
      ((run-program-string
        (lambda (&rest _) (declare (ignore _))
          (values (first fixture) "fixture diagnostic" (second fixture)))))
    (check (handler-case
               (progn (github-api-json-status "/fixture") nil)
             (error () t))
           "transport, status and JSON faults signal errors")))

;;; Scan error handling must preserve the third return, while legacy mocks
;;; and the first two return values remain compatible.
(with-functions
    ((github-raw-text (lambda (&rest _) (declare (ignore _)) "fixture"))
     (github-list-tags (lambda (&rest _) (declare (ignore _)) nil))
     (github-list-releases (lambda (&rest _) (declare (ignore _)) (error "list failure")))
     (github-api-json-status
      (lambda (&rest _) (declare (ignore _)) (error "Latest must not be queried"))))
  (multiple-value-bind (records warnings policy)
      (scan-github-repository (json-object (cons "full_name" "taffish/fixture")))
    (check (null records) "empty repository scan records are unchanged")
    (check (= 1 (length warnings)) "release list failure produces one scan warning")
    (check (equal "unavailable" (json-ref policy "status")) "release list failure supplies unavailable policy")
    (check (equal "unavailable" (json-ref policy "release_status")) "failed list cannot authorize fallback")))

(with-functions
    ((github-list-org-repositories
      (lambda (_)
        (declare (ignore _))
        (mapcar (lambda (name) (json-object (cons "full_name" name)))
                '("Taffish/First" "taffish/second"))))
     (scan-github-repository
      (lambda (repo &key include-default-branch)
        (declare (ignore include-default-branch))
        (let ((name (repo-full-name repo)))
          (when (equal name "Taffish/First") (sleep 0.01))
          (values (list name) nil (github-unavailable-release-policy))))))
  (multiple-value-bind (records warnings policies)
      (scan-github-organization "taffish" :jobs 2)
    (check (equal '("Taffish/First" "taffish/second") records) "scan record order and repository spelling are unchanged")
    (check (null warnings) "scan warnings are unchanged")
    (check (equal '("taffish/first" "taffish/second") (mapcar #'car (cdr policies)))
           "policy aggregation follows repository input order despite concurrent completion")
    (check (json-object-p (json-ref policies (normalize-slug "Taffish/First")))
           "policy keys match normalized record repository identity")))

;;; Raw GETs distinguish a missing file from a failed request. Use the real
;;; status parser and a stub process so no HTTP call can leave the test.
(dolist (fixture '(("403" 22 "HTTP 403") ("429" 22 "HTTP 429")
                   ("503" 22 "HTTP 503") ("404" 28 "curl exit 28")
                   ("000" 6 "curl exit 6") ("invalid" 0 "valid HTTP status")))
  (destructuring-bind (status code expected) fixture
    (with-functions
        ((run-program-string
          (lambda (program args &key ignore-error-status)
            (declare (ignore program ignore-error-status))
            (check (every (lambda (option)
                            (let ((value (second (member option args :test #'string=))))
                              (and value (plusp (parse-integer value)))))
                          '("--connect-timeout" "--max-time" "--retry-max-time"))
                   "raw requests have connection, transfer and retry limits")
            (values (format nil "private body~%~A" status) "private diagnostic" code))))
      (let ((message (handler-case (progn (github-raw-text "taffish/fixture" "main" "test") nil)
                       (error (c) (princ-to-string c)))))
        (check (and message (search expected message) (not (search "private" message)))
               (format nil "raw error preserves ~A without the response body" expected))))))

(defparameter *scan-toml*
  "[package]
name = \"fixture\"
kind = \"tool\"
version = \"1.0\"
release = 1
main = \"src/main.taf\"
[repository]
url = \"https://github.com/taffish/fixture\"
[command]
name = \"taf-fixture\"
[runtime]
pipe = true
command_mode = true
[container]
image = \"example:1.0-r1\"
dockerfile = \"docker/Dockerfile\"
[smoke]
exist = [\"example\"]
")

(defun scan-tag-fixture (name commit)
  (json-object (cons "name" name)
               (cons "commit" (json-object (cons "sha" commit)))))

;;; A Release can still be marked Latest while tag discovery is down. Feed
;;; the real scanner policy into default selection without reading production data.
(let* ((repo "taffish/fixture")
       (repo-json (json-object (cons "full_name" repo)))
       (tag "v1.0-r1")
       (sha (make-string 40 :initial-element #\a))
       (latest (release-fixture tag))
       (tags (list (scan-tag-fixture tag sha)))
       (latest-status 200))
  (with-functions
      ((github-raw-text (constantly *scan-toml*))
       (github-list-tags (lambda (_) (declare (ignore _))
                           (if (eq tags :outage) (error "tag lookup failed") tags)))
       (github-list-releases (constantly (list latest (release-fixture "v2.0-r1" :pre t))))
       (github-api-json-status (lambda (_) (declare (ignore _))
                                 (values (when (= latest-status 200) latest) latest-status)))
       (read-optional-index-object (constantly nil)))
    (multiple-value-bind (records warnings policy) (scan-github-repository repo-json)
      (check (and (null warnings) (equal "latest" (json-ref policy "status"))
                  (equal "2026-10-02T00:00:00Z" (getf (first records) :published-at))
                  (equal "github-release" (getf (first records) :published-at-source)))
             "successful tag discovery keeps release dates and Latest")
      (let* ((healthy (build-index-json records nil))
             (failed (build-index-json records nil :default-selection-failures
                                       (list (failure-record (first records) "source" "drift")))))
        (setf tags :outage)
        (dolist (status '(200 404))
          (setf latest-status status)
          (multiple-value-bind (fresh diagnostics fallback) (scan-github-repository repo-json)
            (check (and (null fresh) (= 1 (length diagnostics))
                        (search "failed to list tags" (getf (first diagnostics) :message)))
                   "a failed tag lookup is distinct from an empty tag list")
            (check (and (equal "unavailable" (json-ref fallback "status"))
                        (eq :null (json-ref fallback "latest_tag")))
                   (format nil "tag outage prevents a new recommendation even with Latest HTTP ~D" status))
            (check (and (equal "available" (json-ref fallback "release_status"))
                        (equal "stable" (json-ref (json-ref fallback "releases") tag))
                        (equal "prerelease" (json-ref (json-ref fallback "releases") "v2.0-r1")))
                   "tag outage preserves independently verified release channels")
            (flet ((defaults (previous)
                     (let* ((context (make-default-selection-context
                                      nil (json-object (cons repo fallback))
                                      :github-scan t :previous-index previous))
                            (index (build-index-json records nil :default-selection context)))
                       (list (json-ref (json-ref (json-ref index "packages") "fixture") "latest")
                             (json-ref (json-ref (json-ref index "commands") "taf-fixture") "version")))))
              (check (equal '(nil nil) (defaults failed))
                     "tag outage cannot restore the package or command after a source failure")
              (check (equal '("1.0-r1" "1.0-r1") (defaults healthy))
                     "tag outage preserves a verified prior recommendation")))))
      (setf tags nil latest-status 404)
      (multiple-value-bind (empty diagnostics available) (scan-github-repository repo-json)
        (check (and (null empty) (null diagnostics) (equal "none" (json-ref available "status")))
               "successful empty tag lookup still honors a confirmed missing Latest")))))

(let* ((repo "taffish/fixture")
       (sha (make-string 40 :initial-element #\a))
       (missing (make-string 40 :initial-element #\b))
       (invalid (make-string 40 :initial-element #\c))
       (outage (make-string 40 :initial-element #\d))
       (mismatch (make-string 40 :initial-element #\e))
       (tags (list (scan-tag-fixture "v2.0-r1" missing)
                   (scan-tag-fixture "v3.0-r1" invalid)
                   (scan-tag-fixture "v4.0-r1" outage)
                   (scan-tag-fixture "v5.0-r1" mismatch)
                   (scan-tag-fixture "v6.0-r1" "malformed")
                   (scan-tag-fixture "v1.0-r1" sha))))
  (with-functions
      ((github-list-org-repositories
        (lambda (_) (declare (ignore _))
          (mapcar (lambda (name) (json-object (cons "full_name" name)))
                  (list "taffish/non-app" "taffish/unavailable" repo))))
       (github-list-tags
        (lambda (name)
          (unless (equal name repo) (error "unexpected tag lookup"))
          tags))
       (github-release-time-map
        (lambda (_) (declare (ignore _))
          (values nil (github-release-policy "none" nil "available" (json-object)))))
       (run-program-string
        (lambda (program args &key ignore-error-status)
          (declare (ignore program ignore-error-status))
          (let ((url (car (last args))))
            (cond
              ((or (search "taffish/non-app/" url) (search missing url))
               (values (format nil "~%404") "" 22))
              ((search "taffish/unavailable/" url) (values (format nil "~%000") "" 28))
              ((search invalid url) (values (format nil "bad manifest~%200") "" 0))
              ((and (search outage url) (search "docs/help.md" url))
               (values (format nil "~%503") "" 22))
              (t (values (format nil "~A~%200" *scan-toml*) "" 0)))))))
    (multiple-value-bind (records warnings policies unreadable)
        (scan-github-organization "taffish" :jobs 3)
      (check (equal (list sha) (mapcar (lambda (r) (getf r :source-commit)) records))
             "failed repository and failed tags do not suppress the valid release")
      (check (and (= 6 (length warnings))
                  (not (json-ref policies "taffish/non-app"))
                  (equal "unavailable" (json-ref (json-ref policies "taffish/unavailable") "status"))
                  (equal "none" (json-ref (json-ref policies repo) "status")))
             "only a clean 404 on the default manifest silently excludes a non-app")
      (dolist (expected '(("main" "curl exit 28") ("v2.0-r1" "HTTP 404")
                          ("v4.0-r1" "HTTP 503") ("v5.0-r1" "does not match")
                          ("v6.0-r1" "commit SHA")))
        (let ((warning (find (first expected) warnings :key (lambda (w) (getf w :ref)) :test #'equal)))
          (check (and warning (search (second expected) (getf warning :message)))
                 (format nil "diagnostic for ~A retains ~A" (first expected) (second expected)))))
      (check (equal unreadable
                    (loop for commit in (list missing invalid outage mismatch)
                          for n from 2
                          collect (list :repository repo :ref (format nil "v~D.0-r1" n)
                                        :commit commit :version-id (format nil "~D.0-r1" n))))
             "unreadable tag identities retain exact SHA and tag, excluding malformed and valid records"))))

(let* ((repo "taffish/fixture")
       (sha (make-string 40 :initial-element #\a))
       (paths '("src/main.taf" "docs/help.md" "docker/Dockerfile"))
       (verified (make-hash-table :test #'equal))
       (calls nil))
  (with-functions
      ((github-list-org-repositories
        (lambda (_) (declare (ignore _)) (list (json-object (cons "full_name" repo)))))
       (github-list-tags
        (lambda (_) (declare (ignore _)) (list (scan-tag-fixture "v1.0-r1" sha))))
       (github-release-time-map (lambda (_) (declare (ignore _)) nil))
       (github-raw-text
        (lambda (name ref path)
          (push (list name ref path) calls)
          (if (equal path "taffish.toml") *scan-toml* "fixture"))))
    (dolist (path paths)
      (setf (gethash (list repo sha path) verified) t))
    (setf (gethash (list repo sha "taffish.toml") verified) t)
    (let ((cached (scan-github-organization "taffish" :verified-paths verified)))
      (check (and (= 1 (length cached))
                  (equal calls (list (list repo sha "taffish.toml") (list repo "main" "taffish.toml"))))
             "only previously verified SHA paths are reused, both manifests are read")
      (setf calls nil)
      (check (and (equal cached (scan-github-organization "taffish")) (= 5 (length calls)))
             "uncached scan checks every path and yields the same record"))
    (dolist (identity (list (list "taffish/other" sha "v1.0-r1")
                            (list repo (make-string 40 :initial-element #\b) "v1.0-r1")
                            (list repo sha "main")))
      (setf calls nil)
      (scan-github-ref (first identity) (third identity)
                       :commit (second identity) :verified-paths verified)
      (check (= 4 (length calls)) "repository, SHA or branch mismatch bypasses the path cache"))
    (remhash (list repo sha "docs/help.md") verified)
    (setf calls nil)
    (scan-github-ref repo "v1.0-r1" :commit sha :verified-paths verified)
    (check (equal calls (list (list repo sha "docs/help.md") (list repo sha "taffish.toml")))
           "an unverified path at a known commit still needs a fresh check")))

(format t "1..~D~%~D metadata checks, ~D failures.~%" *checks* *checks* *failures*)
(uiop:quit (if (zerop *failures*) 0 1))
