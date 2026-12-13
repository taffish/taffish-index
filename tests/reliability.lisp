#!/usr/bin/env sbcl --script
;; Offline regressions for production boundaries, using only private output.
(require :asdf)
(let ((root (uiop:pathname-parent-directory-pathname
             (uiop:pathname-directory-pathname *load-pathname*))))
  (dolist (file '("package" "util" "concurrency" "json" "toml" "project"
                  "github" "index" "pipeline" "cli"))
    (load (merge-pathnames (format nil "src/~A.lisp" file) root))))
(in-package :taffish.index)

(defvar *checks* 0)
(defun check (condition label)
  (unless condition (error "Failed: ~A" label))
  (format t "ok ~D - ~A~%" (incf *checks*) label))

(defmacro rejects (form message)
  `(check (handler-case (progn ,form nil)
            (error (e) (search ,message (princ-to-string e) :test #'char-equal)))
          ,message))

(defparameter *when* "2026-12-13T00:00:00Z")
(defparameter *sha* (make-string 40 :initial-element #\a))
(defun fixture (name &optional (version "1.0.0"))
  (let ((repo (format nil "taffish/~A" name)))
    (validate-project-from-toml
     (format nil "[package]
name = \"~A\"
kind = \"tool\"
version = \"~A\"
release = 1
main = \"src/main.taf\"
[repository]
url = \"https://github.com/~A\"
[command]
name = \"taf-~A\"
[runtime]
pipe = true
command_mode = true
[container]
image = \"ghcr.io/~A:~A-r1\"
dockerfile = \"docker/Dockerfile\"
[smoke]
test = [\"true\"]
" name version repo name repo version)
     (constantly t) :source-repository repo :ref (release-tag version 1)
     :commit *sha* :enforce-repository t)))

(let* ((text (coerce (loop for code below 32 collect (code-char code)) 'string))
       (encoded (write-json-string text :indent nil)))
  (check (notany (lambda (ch) (< (char-code ch) 32)) encoded)
         "every JSON control character is escaped")
  (check (equal text (parse-json encoded)) "all control characters round-trip")
  (check (equal "ok" (uiop:run-program
                       '("python3" "-B" "-c"
                         "import json,sys;assert json.load(sys.stdin)==''.join(map(chr,range(32)));print('ok',end='')")
                       :input (make-string-input-stream encoded) :output :string))
         "independent JSON decoder accepts diagnostic text"))

(let ((good (fixture "demo"))
      (missing (copy-record-set (fixture "other") :smoke nil)))
  (multiple-value-bind (accepted tasks failures)
      (classify-pipeline-records (list good missing) (previous-record-map nil)
                                 nil *when* "test" *default-pipeline-backends*)
    (check (and (null accepted) (= 1 (length tasks))
                (equal (record-cache-key good) (getf (first tasks) :task-id)))
           "a missing smoke table does not stop its valid neighbor")
    (check (and (= 1 (length failures))
                (equal "smoke" (json-ref (first failures) "stage"))
                (equal "taffish/other" (json-ref (first failures) "repository")))
           "the invalid container fails individually"))
  (rejects (build-index-json (list good good) nil) "duplicate package version")
  (rejects (build-index-json
            (list good (copy-record-set good :source-repository "taffish/other")) nil)
           "multiple repositories")
  (rejects (build-index-json
            (list good (copy-record-set missing :command-name "taf-demo")) nil)
           "multiple packages"))

(call-with-temporary-directory
 (lambda (dir)
   (let ((index (merge-pathnames "index.json" dir))
         (gate (merge-pathnames "gate-state.json" dir))
         (sidecar (merge-pathnames "default-selection.json" dir)))
     (check (null (read-previous-index dir)) "empty output permits bootstrap")
     (write-string-file index "{bad")
     (rejects (read-previous-index dir) "index.json")
     (write-string-file index "{}")
     (rejects (read-previous-index dir) "index.json")
     (write-json-file index (build-index-json (list (fixture "demo")) nil))
     (check (= 1 (length (read-previous-index dir))) "old v1 index stays readable")
     (write-string-file sidecar "{}")
     (rejects (make-default-selection-context dir nil) "default-selection.json")
     (delete-file sidecar)
     (write-string-file gate "protected")
     (rejects (build-index :output-dir dir) "gate-state.json")
     (check (equal "protected" (read-string-file gate)) "staged state untouched")
     (delete-file index)
     (rejects (read-previous-index dir) "index.json"))))

(defmacro with-replacement ((name function) &body body)
  (let ((old (gensym)))
    `(let ((,old (symbol-function ',name)))
       (unwind-protect
            (progn (setf (symbol-function ',name) ,function) ,@body)
         (setf (symbol-function ',name) ,old)))))

(defun demo-policy (latest)
  (json-object
   (cons "taffish/demo"
         (github-release-policy
          "latest" latest "available"
          (json-object (cons "v1.0.0-r1" "stable") (cons "v2.0.0-r1" "stable"))))))

(defun make-plan (dir &rest options)
  (apply #'collect-pipeline-scan :org "taffish" :index-dir dir :jobs 1
         :generated-at *when* :generation "test" :platform "linux/amd64"
         :backends *default-pipeline-backends* options))

(defun aggregate-empty-plan (dir plan)
  (check (null (json-array-field plan "tasks")) "no runtime work expected")
  (let* ((manifest (inspect-pipeline-plan plan))
         (results (loop for backend in *default-pipeline-backends*
                        collect (run-backend-phase manifest backend 1))))
    (aggregate-pipeline plan manifest results dir)))

(call-with-temporary-directory
 (lambda (dir)
   (let* ((record (copy-record-set (fixture "demo")
                                   :trust '(:source "taffish-index" :status "passed")))
          (task-id (record-cache-key record))
          (policy (demo-policy "v1.0.0-r1"))
          (observed (observation-json task-id "v1.0.0-r1" *sha* nil nil))
          (changed (list :repository "taffish/demo" :ref "v1.0.0-r1"
                         :version-id "1.0.0-r1" :commit (make-string 40 :initial-element #\b)))
          (index-path (merge-pathnames "index.json" dir))
          (seen nil))
     (write-json-file index-path (build-index-json (list record) nil))
     (with-replacement
         (scan-github-organization
          (lambda (org &key verified-paths &allow-other-keys)
            (declare (ignore org))
            (setf seen verified-paths)
            (values nil nil policy (list changed))))
       (let ((plan (make-plan dir)))
         (check (= 3 (hash-table-count seen)) "three pinned existence checks are reusable")
         (check (equal "source" (json-ref (first (json-array-field plan "failures")) "stage"))
                "unreadable moved tag still fails source identity")
         (let* ((result (aggregate-empty-plan dir plan))
                (package (json-ref (json-ref result "packages") "demo")))
           (check (= 1 (json-ref (json-ref result "counts") "versions"))
                  "retain snapshot of original release")
           (check (json-nullish-p (json-ref package "latest"))
                  "do not recommend a known moved release")))
       (make-plan dir :force-recheck t)
       (check (null seen) "forced scan bypasses path reuse"))
     (let* ((obs (list observed))
            (empty (previous-record-map nil))
            (drift (unreadable-source-failures (list changed) empty nil (observation-map obs))))
       (check (gethash task-id drift) "drift before first acceptance is still reported")
       (setf (gethash task-id empty) '(:ref "vother"))
       (check (null (include-observed-rejections nil obs empty))
              "mismatched rejection preserves observed ref")
       (setf (gethash task-id empty)
             '(:repository "taffish/demo" :version-id "1.0.0-r1"
               :ref "v1.0.0-r1" :reason "fixture"))
       (multiple-value-bind (reported ids) (include-observed-rejections nil obs empty)
         (check (equal (list task-id) ids) "matching rejection prunes observed ref")
         (check (equal "v1.0.0-r1" (json-ref (first reported) "ref"))
                "absent release rejection is explicit in the report")
         (check (= 1 (length (include-observed-rejections reported obs empty)))
                "an existing rejection is reported exactly once"))))))

(call-with-temporary-directory
 (lambda (dir)
   (let* ((key "taffish/demo|1.0.0-r1")
          (obs (observation-json key "v1.0.0-r1" *sha* nil nil))
          (state (merge-pathnames "gate-state.json" dir)))
     (write-json-file (merge-pathnames "index.json" dir) (build-index-json nil nil))
     (write-json-file state (gate-state-json *when* "test" nil (list key) (list obs)))
     (with-replacement (scan-github-organization (constantly nil))
       (aggregate-empty-plan dir (make-plan dir)))
     (check (equal (list key) (json-array-field (json-file state) "retry_tasks"))
            "brief discovery outage preserves retry with observation")
     (call-with-temporary-directory
      (lambda (previous)
        (let ((rule (merge-pathnames "rejections.toml" previous))
              (*when* "2026-12-13T01:00:00Z"))
          (dolist (file '("index.json" "gate-state.json" "default-selection.json"))
            (uiop:copy-file (merge-pathnames file dir) (merge-pathnames file previous)))
          (copy-existing-report-history dir previous)
          (uiop:copy-file (merge-pathnames "reports/latest.json" dir)
                          (merge-pathnames "reports/latest.json" previous))
          (write-string-file rule "[demo]
repository = \"taffish/demo\"
version_id = \"1.0.0-r1\"
ref = \"v1.0.0-r1\"
reason = \"fixture\"
")
          (with-replacement (scan-github-organization (constantly nil))
            (aggregate-empty-plan dir (make-plan dir :rejected-releases-file rule)))
          (check (and (null (json-array-field (json-file state) "observations"))
                      (null (json-array-field (json-file state) "retry_tasks")))
                 "exact rejection clears the absent task and its retry")
          (check (search "rejected: 1"
                         (uiop:run-program
                          (list "python3" "-B"
                                (namestring (merge-pathnames "scripts/check-index-bundle.py"
                                                             *pipeline-repository-root*))
                                (namestring dir) "--require-staged" "--previous" (namestring previous))
                          :output :string))
                 "publication check accepts the matching rejection receipt")))))))

(let* ((record (fixture "demo"))
       (task (list :task-id (record-cache-key record) :record record))
       (digest (format nil "sha256:~A" (make-string 64 :initial-element #\d)))
       (raw-target nil))
  (with-replacement (program-available-p (constantly t))
    (with-replacement
        (run-command
         (lambda (program args &rest options)
           (declare (ignore program options))
           (if (member "--raw" args :test #'equal)
               (progn (setf raw-target (car (last args))) (values t "{}" "" 0))
               (values t (format nil "Digest: ~A~%" digest) "" 0))))
      (let ((outcome (inspect-one-pipeline-task task "linux/amd64" #'inspect-container-image)))
        (check (equal raw-target (format nil "ghcr.io/taffish/demo@~A" digest))
               "raw platform request uses first digest")
        (check (and (eq :failed (getf outcome :status))
                    (equal digest (json-ref (getf outcome :failure) "observed_digest"))
                    (equal digest (json-ref (getf outcome :observation) "image_digest")))
               "platform failure does not lose the observed digest")))))

(let* ((low (fixture "demo"))
       (high (fixture "demo" "2.0.0"))
       (context (json-object (cons "repositories" (demo-policy "v1.0.0-r1"))))
       (renamed (copy-record-set high :command-name "taf-new"))
       (index (build-index-json (list low renamed) nil :default-selection context))
       (pkg (json-ref (json-ref index "packages") "demo")))
  (check (equal "taf-demo" (json-ref (json-ref pkg "command") "name"))
         "package command follows recommendation across rename"))

;; GitHub Latest selects the install default. Only the original version rank
;; determines when a deterministic advisory smoke failure is superseded.
(let* ((low (fixture "demo"))
       (high (fixture "demo" "2.0.0"))
       (digest (format nil "sha256:~A" (make-string 64 :initial-element #\c)))
       (signature (smoke-signature (getf low :smoke)))
       (evidence
         (loop for backend in *default-pipeline-backends* collect
               (cons backend
                     (json-object (cons "status" (if (equal backend "podman") "failed" "passed"))
                                  (cons "failure_kind" "smoke") (cons "platform" "linux/amd64")
                                  (cons "policy_generation" "test") (cons "source_commit" *sha*)
                                  (cons "image_digest" digest) (cons "smoke_sha256" signature)))))
       (prior (copy-record-set
               low :container (copy-record-set (getf low :container) :digest digest)
               :smoke (copy-record-set (getf low :smoke) :policy-generation "test"
                                       :platform "linux/amd64" :required-backends '("docker")
                                       :advisory-backends '("podman" "apptainer")
                                       :backend-results evidence))))
  (call-with-temporary-directory
   (lambda (dir)
     (write-json-file (merge-pathnames "index.json" dir)
                      (build-index-json (list prior high) nil))
     (with-replacement
         (scan-github-organization
          (lambda (&rest args)
            (declare (ignore args))
            (values (list low high) nil (demo-policy "v1.0.0-r1"))))
       (let* ((index (aggregate-empty-plan dir (make-plan dir)))
              (counts (json-ref index "counts"))
              (tasks (json-array-field (make-plan dir :retry-failed t) "tasks")))
         (check (equal "1.0.0-r1" (json-ref (json-ref (json-ref index "packages") "demo") "latest"))
                "a lower stable Latest remains the installation default")
         (check (and (= 0 (json-ref counts "latest_advisory_failed"))
                     (= 1 (json-ref counts "historical_advisory_failed"))
                     (= 1 (json-ref counts "advisory_failed")))
                "changing Latest leaves rank-based advisory reporting intact")
         (check (and (= 1 (length tasks))
                     (equal (record-cache-key low) (json-ref (first tasks) "task_id")))
                "explicit retry still selects the historical failure"))))))

(call-with-temporary-directory
 (lambda (dir)
   (let ((report (merge-pathnames "reports/2020_01_01T00_00_00Z.json" dir))
         (user-file (merge-pathnames "other.txt" dir)))
     (write-string-file report "history")
     (write-string-file user-file "keep")
     (build-index :output-dir dir)
     (check (and (equal "history" (read-string-file report))
                 (equal "keep" (read-string-file user-file)))
            "legacy builds preserve dated reports and unrelated files"))))

(call-with-temporary-directory
 (lambda (dir)
   (let* ((low (fixture "demo"))
          (other (fixture "demo" "1.1.0"))
          (renamed (copy-record-set (fixture "demo" "2.0.0") :command-name "taf-new"))
          (records (list low other renamed))
          (prior (build-index-json records nil :default-selection
                                  (json-object (cons "repositories" (demo-policy "v1.0.0-r1")))))
          (selection (make-default-selection-context
                      dir (demo-policy "v2.0.0-r1") :previous-index prior :github-scan t))
          (failures (list (failure-record renamed "source" "drift")))
          (index (build-index-json records nil :default-selection selection
                                   :default-selection-failures failures)))
     (check (and (equal "1.0.0-r1" (json-ref (json-ref (json-ref index "packages") "demo") "latest"))
                 (equal "1.0.0-r1" (json-ref (json-ref (json-ref index "commands") "taf-demo") "version")))
            "failed renamed Latest retains the exact lower package and command default"))))

(format t "All ~D reliability checks passed.~%" *checks*)
