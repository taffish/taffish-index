(in-package :taffish.index)

(defparameter *schema-version* "taffish.index/v1")

(defun bool-json (value)
  (if value t :false))

(defun dependency-version-json (versions)
  (if (and versions (null (cdr versions)))
      (car versions)
      (cons :array (or versions nil))))

(defun dependencies-json (dependencies)
  (let (pairs)
    (dolist (dep dependencies)
      (push (cons (plist-ref dep :command)
                  (dependency-version-json (plist-ref dep :versions)))
            pairs))
    (cons :object (nreverse pairs))))

(defun platform-json (platform)
  (json-object
   (cons "os" (cons :array (or (plist-ref platform :os) nil)))
   (cons "arch" (cons :array (or (plist-ref platform :arch) nil)))
   (cons "container" (plist-ref platform :container))
   (cons "min_cpus" (or (plist-ref platform :min-cpus) :null))
   (cons "min_memory_mb" (or (plist-ref platform :min-memory-mb) :null))))

(defun string-list-json (values)
  (cons :array (or values nil)))

(defun meta-json (meta)
  (if meta
      (let* ((categories (plist-ref meta :categories))
             (description (plist-ref meta :description)))
        (json-object
         (cons "domain" (or (plist-ref meta :domain) :null))
         (cons "category" (or (first categories) :null))
         (cons "categories" (string-list-json categories))
         (cons "keywords" (string-list-json (plist-ref meta :keywords)))
         (cons "summary" (or description :null))
         (cons "description" (or description :null))))
      :null))

(defun alist-json-object (alist)
  (cons :object
        (sort (copy-list (or alist nil)) #'string< :key #'car)))

(defun platform-digests-json (platform-digests)
  (alist-json-object platform-digests))

(defun smoke-json (smoke)
  (if smoke
      (apply
       #'json-object
       (append
        (list
         (cons "backend" (plist-ref smoke :backend))
         (cons "timeout" (plist-ref smoke :timeout))
         (cons "exist" (string-list-json (plist-ref smoke :exist)))
         (cons "test" (string-list-json (plist-ref smoke :test)))
         (cons "status" (or (plist-ref smoke :status) :null))
         (cons "checked_at" (or (plist-ref smoke :checked-at) :null))
         (cons "backend_used" (or (plist-ref smoke :backend-used) :null)))
        (when (plist-ref smoke :policy-generation)
          (list
           (cons "policy_generation" (plist-ref smoke :policy-generation))
           (cons "platform" (or (plist-ref smoke :platform) :null))
           (cons "required_backends"
                 (string-list-json (plist-ref smoke :required-backends)))
           (cons "advisory_backends"
                 (string-list-json (plist-ref smoke :advisory-backends)))
           (cons "backend_results"
                 (alist-json-object (plist-ref smoke :backend-results)))))))
      :null))

(defun trust-json (trust)
  (if trust
      (json-object
       (cons "status" (or (plist-ref trust :status) :null))
       (cons "checked_at" (or (plist-ref trust :checked-at) :null))
       (cons "policy" (or (plist-ref trust :policy) :null))
       (cons "source" (or (plist-ref trust :source) :null)))
      :null))

(defun container-json (container)
  (if container
      (json-object
       (cons "image" (or (plist-ref container :image) :null))
       (cons "dockerfile" (or (plist-ref container :dockerfile) :null))
       (cons "image_tag" (or (plist-ref container :image-tag) :null))
       (cons "image_tag_matches_version"
             (bool-json (plist-ref container :image-tag-matches-version)))
       (cons "digest" (or (plist-ref container :digest) :null))
       (cons "platforms" (string-list-json (plist-ref container :platforms)))
       (cons "platform_digests"
             (platform-digests-json (plist-ref container :platform-digests))))
      :null))

(defparameter *upstream-json-fields*
  '(("name" . :name)
    ("type" . :type)
    ("url" . :url)
    ("homepage" . :homepage)
    ("repository" . :repository)
    ("release_url" . :release-url)
    ("docker_image" . :docker-image)
    ("version" . :version)
    ("license" . :license)
    ("citation" . :citation)
    ("doi" . :doi)
    ("pmid" . :pmid)))

(defun upstream-json (upstream)
  (when upstream
    (let (pairs)
      (dolist (field *upstream-json-fields*)
        (let ((value (plist-ref upstream (cdr field))))
          (when value
            (push (cons (car field) value) pairs))))
      (when pairs
        (cons :object (nreverse pairs))))))

(defun project-record-json (record)
  (let ((container (plist-ref record :container))
        (upstream (upstream-json (plist-ref record :upstream))))
    (apply
     #'json-object
     (append
      (list
       (cons "name" (plist-ref record :name))
       (cons "kind" (plist-ref record :kind))
       (cons "version" (plist-ref record :version))
       (cons "release" (plist-ref record :release))
       (cons "version_id" (plist-ref record :version-id))
       (cons "tag" (plist-ref record :tag))
       (cons "published_at" (or (plist-ref record :published-at) :null))
       (cons "published_at_source" (or (plist-ref record :published-at-source) :null))
       (cons "license" (or (plist-ref record :license) :null))
       (cons "repository_url" (plist-ref record :repository-url))
       (cons "repository_slug" (plist-ref record :repository-slug))
       (cons "command"
             (json-object
              (cons "name" (plist-ref record :command-name))))
       (cons "runtime"
             (json-object
              (cons "pipe" (bool-json (plist-ref record :runtime-pipe)))
              (cons "command_mode" (bool-json (plist-ref record :runtime-command-mode)))))
       (cons "dependencies"
             (dependencies-json (or (plist-ref record :dependencies) nil)))
       (cons "platform"
             (platform-json (or (plist-ref record :platform)
                                (list :os nil :arch nil :container "optional"))))
       (cons "meta" (meta-json (plist-ref record :meta)))
       (cons "paths"
             (json-object
              (cons "main" (plist-ref record :main))
              (cons "help" (plist-ref record :help))
              (cons "dockerfile" (or (plist-ref container :dockerfile) :null))))
       (cons "container"
             (container-json container))
       (cons "smoke" (smoke-json (plist-ref record :smoke)))
       (cons "trust" (trust-json (plist-ref record :trust)))
       (cons "source"
             (json-object
              (cons "repository" (plist-ref record :source-repository))
              (cons "ref" (or (plist-ref record :source-ref) :null))
              (cons "commit" (or (plist-ref record :source-commit) :null))
              (cons "html_url" (or (plist-ref record :source-html-url) :null)))))
      (when upstream
        (list (cons "upstream" upstream)))))))

(defun warning-json (warning)
  (json-object
   (cons "repository" (plist-ref warning :repository))
   (cons "ref" (or (plist-ref warning :ref) :null))
   (cons "message" (plist-ref warning :message))))

(defun sort-records (records)
  (sort (copy-list records)
        (lambda (a b)
          (let ((name-a (plist-ref a :name))
                (name-b (plist-ref b :name)))
            (if (string= name-a name-b)
                (> (compare-version-release a b) 0)
                (string< name-a name-b))))))

(defun hash-values (table)
  (let (values)
    (maphash (lambda (_ value)
               (declare (ignore _))
               (push value values))
             table)
    values))

(defun sorted-object-from-hash (table value-fn)
  (let (pairs)
    (maphash (lambda (key value)
               (push (cons key (funcall value-fn value)) pairs))
             table)
    (cons :object (sort pairs #'string< :key #'car))))

(defun package-entry-json (entry)
  (let ((versions (getf entry :versions)))
    (json-object
     (cons "name" (getf entry :name))
     (cons "latest" (getf entry :latest))
     (cons "recent_version" (or (getf entry :recent-version) :null))
     (cons "recent_at" (or (getf entry :recent-at) :null))
     (cons "repository_url" (getf entry :repository-url))
     (cons "command"
           (json-object
            (cons "name" (getf entry :command-name))))
     (cons "versions"
           (sorted-object-from-hash versions #'project-record-json)))))

(defun record-newer-by-published-at-p (candidate current)
  (let ((candidate-time (plist-ref candidate :published-at))
        (current-time (and current (plist-ref current :published-at))))
    (cond
      ((and (stringp candidate-time)
            (stringp current-time))
       (string> candidate-time current-time))
      ((stringp candidate-time) t)
      ((stringp current-time) nil)
      ((null current) t)
      (t (> (compare-version-release candidate current) 0)))))

(defun register-record (record packages commands repositories)
  (let* ((name (plist-ref record :name))
         (version-id (plist-ref record :version-id))
         (command-name (plist-ref record :command-name))
         (source-repo (plist-ref record :source-repository))
         (package (or (gethash name packages)
                      (setf (gethash name packages)
                            (list :name name
                                  :latest version-id
                                  :recent-version version-id
                                  :recent-at (plist-ref record :published-at)
                                  :repository-url (plist-ref record :repository-url)
                                  :source-repository source-repo
                                  :command-name command-name
                                  :versions (make-hash-table :test #'equal))))))
    (unless (equalp source-repo (getf package :source-repository))
      (error "package ~A claimed by multiple repositories: ~A and ~A"
             name (getf package :source-repository) source-repo))
    (when (gethash version-id (getf package :versions))
      (error "duplicate package version: ~A ~A" name version-id))
    (setf (gethash version-id (getf package :versions)) record)
    (let ((latest (gethash (getf package :latest) (getf package :versions))))
      (when (or (null latest)
                (> (compare-version-release record latest) 0))
        (setf (getf package :latest) version-id)))
    (let ((recent (gethash (getf package :recent-version)
                           (getf package :versions))))
      (when (record-newer-by-published-at-p record recent)
        (setf (getf package :recent-version) version-id
              (getf package :recent-at) (plist-ref record :published-at))))
    (let ((command-entry (gethash command-name commands)))
      (when (and command-entry (not (equal name (getf command-entry :package))))
        (error "command ~A claimed by multiple packages: ~A and ~A"
               command-name (getf command-entry :package) name))
      (when (or (null command-entry)
                (> (compare-version-release
                    record
                    (gethash (getf command-entry :version)
                             (getf (gethash (getf command-entry :package) packages)
                                   :versions)))
                   0))
        (setf (gethash command-name commands)
              (list :package name :version version-id))))
    (let ((repo-entry (or (gethash source-repo repositories)
                          (setf (gethash source-repo repositories)
                                (list :repository source-repo :packages nil)))))
      (unless (member name (getf repo-entry :packages) :test #'string=)
        (push name (getf repo-entry :packages))))))

(defun command-entry-json (entry)
  (json-object
   (cons "package" (getf entry :package))
   (cons "version" (getf entry :version))))

(defun repository-entry-json (entry)
  (json-object
   (cons "repository" (getf entry :repository))
   (cons "packages"
         (cons :array (sort (copy-list (getf entry :packages)) #'string<)))))

(define-condition index-gate-error (error)
  ((stage :initarg :stage :reader gate-error-stage)
   (message :initarg :message :reader gate-error-message)
   (digest :initarg :digest :initform nil :reader gate-error-digest)))

(defmethod print-object ((condition index-gate-error) stream)
  (format stream "~A" (gate-error-message condition)))

(defun gate-error (stage control &rest args)
  (error 'index-gate-error
         :stage stage
         :message (apply #'format nil control args)))

(defun copy-record-set (record &rest key-values)
  (let ((out (copy-list record)))
    (loop for (key value) on key-values by #'cddr do
      (setf (getf out key) value))
    out))

(defun copy-cached-keys (target cache keys)
  (let ((out (copy-list target)))
    (dolist (key keys out)
      (let ((value (plist-ref cache key)))
        (when value
          (setf (getf out key) value))))))

(defun cached-container-record (current previous)
  (cond
    ((and current previous)
     (copy-cached-keys current previous
                       '(:digest :platforms :platform-digests)))
    (current current)
    (t previous)))

(defun cached-smoke-record (current previous)
  (cond
    ((and current previous)
     (copy-cached-keys current previous
                       '(:status :checked-at :backend-used
                         :policy-generation :platform
                         :required-backends :advisory-backends
                         :backend-results)))
    (current current)
    (t previous)))

(defun cached-accepted-record (current previous)
  "Refresh safe parsed metadata while preserving cached trust-gate results."
  (copy-record-set current
                   :container
                   (cached-container-record
                    (plist-ref current :container)
                    (plist-ref previous :container))
                   :smoke
                   (cached-smoke-record
                    (plist-ref current :smoke)
                    (plist-ref previous :smoke))
                   :trust
                   (plist-ref previous :trust)))

(defun json-nullish-p (value)
  (or (null value) (eq value :null)))

(defun json-string-list-value (value)
  (cond
    ((json-array-p value)
     (remove-if-not #'stringp (json-array-values value)))
    ((json-nullish-p value)
     nil)
    (t nil)))

(defun json-bool-value (value)
  (eq value t))

(defun json-int-value (value)
  (and (integerp value) value))

(defun json-object-alist (value)
  (when (json-object-p value)
    (cdr value)))

(defun json-dependencies-plist (dependencies)
  (let (out)
    (dolist (pair (json-object-alist dependencies))
      (let ((versions (cdr pair)))
        (push (list :command (car pair)
                    :versions (cond
                                ((stringp versions) (list versions))
                                ((json-array-p versions)
                                 (json-string-list-value versions))
                                (t nil)))
              out)))
    (nreverse out)))

(defun json-platform-plist (platform)
  (when (json-object-p platform)
    (list :os (json-string-list-value (json-ref platform "os"))
          :arch (json-string-list-value (json-ref platform "arch"))
          :container (or (json-ref platform "container") "optional")
          :min-cpus (json-int-value (json-ref platform "min_cpus"))
          :min-memory-mb (json-int-value (json-ref platform "min_memory_mb")))))

(defun json-platform-digests-alist (platform-digests)
  (let (out)
    (dolist (pair (json-object-alist platform-digests))
      (when (stringp (cdr pair))
        (push (cons (car pair) (cdr pair)) out)))
    (nreverse out)))

(defun json-container-plist (container)
  (unless (json-nullish-p container)
    (list :image (json-ref container "image")
          :dockerfile (json-ref container "dockerfile")
          :image-tag (json-ref container "image_tag")
          :image-tag-matches-version
          (json-bool-value (json-ref container "image_tag_matches_version"))
          :digest (json-ref container "digest")
          :platforms (json-string-list-value (json-ref container "platforms"))
          :platform-digests
          (json-platform-digests-alist (json-ref container "platform_digests")))))

(defun json-meta-plist (meta)
  (unless (json-nullish-p meta)
    (let ((out nil)
          (domain (json-ref meta "domain"))
          (description (or (json-ref meta "description")
                           (json-ref meta "summary")))
          (category (json-ref meta "category"))
          (categories (json-string-list-value (json-ref meta "categories")))
          (keywords (json-string-list-value (json-ref meta "keywords"))))
      (when (stringp domain)
        (setf (getf out :domain) domain))
      (when (and (stringp category)
                 (not (member category categories :test #'string=)))
        (setf categories (append categories (list category))))
      (when categories
        (setf (getf out :categories) categories))
      (when keywords
        (setf (getf out :keywords) keywords))
      (when (stringp description)
        (setf (getf out :description) description))
      out)))

(defun json-smoke-plist (smoke)
  (unless (json-nullish-p smoke)
    (list :backend (json-ref smoke "backend")
          :timeout (json-int-value (json-ref smoke "timeout"))
          :exist (json-string-list-value (json-ref smoke "exist"))
          :test (json-string-list-value (json-ref smoke "test"))
          :status (json-ref smoke "status")
          :checked-at (json-ref smoke "checked_at")
          :backend-used (json-ref smoke "backend_used")
          :policy-generation (json-ref smoke "policy_generation")
          :platform (json-ref smoke "platform")
          :required-backends
          (json-string-list-value (json-ref smoke "required_backends"))
          :advisory-backends
          (json-string-list-value (json-ref smoke "advisory_backends"))
          :backend-results
          (json-object-alist (json-ref smoke "backend_results")))))

(defun json-trust-plist (trust)
  (unless (json-nullish-p trust)
    (list :status (json-ref trust "status")
          :checked-at (json-ref trust "checked_at")
          :policy (json-ref trust "policy")
          :source (json-ref trust "source"))))

(defun json-upstream-plist (upstream)
  (let (out)
    (dolist (field *upstream-json-fields*)
      (let ((value (json-ref upstream (car field))))
        (when (stringp value)
          (setf (getf out (cdr field)) value))))
    out))

(defun json-record-plist (record)
  (let ((command (json-ref record "command"))
        (runtime (json-ref record "runtime"))
        (paths (json-ref record "paths"))
        (source (json-ref record "source"))
        (container (json-ref record "container"))
        (upstream (json-ref record "upstream")))
    (list :name (json-ref record "name")
          :kind (json-ref record "kind")
          :version (json-ref record "version")
          :release (json-int-value (json-ref record "release"))
          :version-id (json-ref record "version_id")
          :tag (json-ref record "tag")
          :published-at (json-ref record "published_at")
          :published-at-source (json-ref record "published_at_source")
          :license (json-ref record "license")
          :repository-url (json-ref record "repository_url")
          :repository-slug (json-ref record "repository_slug")
          :command-name (json-ref command "name")
          :runtime-pipe (json-bool-value (json-ref runtime "pipe"))
          :runtime-command-mode (json-bool-value (json-ref runtime "command_mode"))
          :dependencies (json-dependencies-plist (json-ref record "dependencies"))
          :platform (json-platform-plist (json-ref record "platform"))
          :meta (json-meta-plist (json-ref record "meta"))
          :upstream (json-upstream-plist upstream)
          :main (json-ref paths "main")
          :help (json-ref paths "help")
          :container (json-container-plist container)
          :smoke (json-smoke-plist (json-ref record "smoke"))
          :trust (json-trust-plist (json-ref record "trust"))
          :source-repository (json-ref source "repository")
          :source-ref (json-ref source "ref")
          :source-commit (json-ref source "commit")
          :source-html-url (json-ref source "html_url"))))

(defun previous-index-records (index-json)
  (let ((packages (json-ref index-json "packages"))
        (records nil))
    (dolist (package-pair (json-object-alist packages))
      (let* ((package (cdr package-pair))
             (versions (json-ref package "versions")))
        (dolist (version-pair (json-object-alist versions))
          (push (json-record-plist (cdr version-pair)) records))))
    (nreverse records)))

(defun read-optional-index-object (output-dir filename)
  (let ((path (merge-pathnames filename
                              (uiop:ensure-directory-pathname output-dir))))
    (when (file-exists-p path)
      (handler-case
          (let ((value (parse-json (read-string-file path))))
            (unless (json-object-p value) (error "expected a JSON object"))
            value)
        (error (c)
          (error "cannot read ~A: ~A" path c))))))

(defun read-previous-index (output-dir &optional
                              (document (read-optional-index-object output-dir "index.json")))
  ;; Bootstrap is allowed only when there is no previous publication.
  (unless document
    (when (some (lambda (name)
                  (probe-file (merge-pathnames name (uiop:ensure-directory-pathname output-dir))))
                '("index.json" "gate-state.json" "default-selection.json" "reports/latest.json"))
      (error "missing index.json in existing output ~A" output-dir))
    (return-from read-previous-index nil))
  (let ((packages (json-ref document "packages"))
        (commands (json-ref document "commands"))
        (counts (json-ref document "counts")))
    (unless (and (equal *schema-version* (json-ref document "schema_version"))
                 (json-object-p packages) (json-object-p commands)
                 (every (lambda (pair)
                          (let ((versions (json-ref (cdr pair) "versions")))
                            (and (json-object-p versions) (cdr versions)
                                 (every (lambda (entry)
                                          (and (equal (car pair) (json-ref (cdr entry) "name"))
                                               (equal (car entry) (json-ref (cdr entry) "version_id"))))
                                        (cdr versions)))))
                        (cdr packages)))
      (error "invalid index.json schema or version map in ~A" output-dir))
    (let ((records (previous-index-records document)))
      (when (and counts
                 (not (and (eql (length records) (json-ref counts "versions"))
                           (eql (length (cdr packages)) (json-ref counts "packages"))
                           (eql (length (cdr commands)) (json-ref counts "commands")))))
        (error "index.json counts disagree with records in ~A" output-dir))
      records)))

(defun interface-generation-p (s)
  ;; YYYY-MM-DD.N, real calendar date and a positive, unpadded release number.
  (labels ((digits (start end)
             (every (lambda (c) (char<= #\0 c #\9)) (subseq s start end))))
    (and (>= (length s) 12)
         (char= (char s 4) #\-) (char= (char s 7) #\-)
         (char= (char s 10) #\.) (char/= (char s 11) #\0)
         (digits 0 4) (digits 5 7) (digits 8 10) (digits 11 (length s))
         (let* ((year (parse-integer s :end 4))
                (month (parse-integer s :start 5 :end 7))
                (day (parse-integer s :start 8 :end 10))
                (leap (and (zerop (mod year 4))
                           (or (not (zerop (mod year 100))) (zerop (mod year 400))))))
           (and (plusp year) (<= 1 month 12)
                (<= 1 day (case month
                            (2 (if leap 29 28))
                            ((4 6 9 11) 30)
                            (otherwise 31))))))))

(defun fixed-interface-manifest-url-p (url)
  (let ((prefix "https://raw.githubusercontent.com/taffish/interface-catalog/"))
    (and (string-prefix-p prefix url)
         (let ((parts (split-string (subseq url (length prefix)) #\/)))
           (and (= (length parts) 4)
                (= (length (first parts)) 40)
                (every (lambda (c) (find c "0123456789abcdef")) (first parts))
                (string= (second parts) "releases")
                (interface-generation-p (third parts))
                (string= (fourth parts) "snapshot.json"))))))

(defun retain-published-interface-catalog (index previous)
  ;; Only the prior PUBLIC index is authoritative. The observer's result is
  ;; intentionally not an input: GitHub-only verification cannot enable a URL.
  (let ((pointer (json-ref previous "interface_catalog")))
    (if (and (equal *schema-version* (json-ref previous "schema_version"))
             (= (count "interface_catalog" (cdr previous) :key #'car :test #'equal) 1)
             (json-object-p pointer) (= (length (cdr pointer)) 1)
             (fixed-interface-manifest-url-p (json-ref pointer "manifest_url")))
        (append index (list (cons "interface_catalog" pointer)))
        index)))

;;;; Default-install selection is mutable registry policy, not version identity.
;;;; Keep it outside public records and freeze it in the staged plan.

(defparameter *default-selection-schema* "taffish.index/default-selection-v1")

(defun default-selection-pointer (version record)
  (when (and (stringp version) record)
    (let ((source (json-ref record "source")))
      (json-object
       (cons "version_id" version)
       (cons "repository" (json-ref source "repository"))
       (cons "commit" (json-ref source "commit"))))))

(defun make-default-selection-context (output-dir policies &key github-scan
                              (previous-index (read-optional-index-object output-dir "index.json")))
  (let* ((index previous-index)
         (state (read-optional-index-object output-dir "default-selection.json"))
         (previous nil)
         (previous-commands nil))
    (when (and state
               (not (and (equal (json-ref state "schema_version") *default-selection-schema*)
                         (json-object-p (json-ref state "repositories"))
                         (every (lambda (pair)
                                  (and (json-object-p (cdr pair))
                                       (every (lambda (entry)
                                                (member (cdr entry)
                                                        '("stable" "tag-only" "prerelease" "draft" "unknown")
                                                        :test #'equal))
                                              (cdr (cdr pair)))))
                                (cdr (json-ref state "repositories"))))))
      (error "invalid default-selection.json in ~A" output-dir))
    (dolist (pair (json-object-alist (json-ref index "packages")))
      (let* ((entry (cdr pair))
             (version (json-ref entry "latest"))
             (record (and (stringp version)
                          (json-ref (json-ref entry "versions") version)))
             (pointer (default-selection-pointer version record)))
        (when pointer (push (cons (car pair) pointer) previous))))
    (dolist (pair (json-object-alist (json-ref index "commands")))
      (let* ((entry (cdr pair))
             (version (json-ref entry "version"))
             (package (json-ref (json-ref index "packages") (json-ref entry "package")))
             (record (and (stringp version)
                          (json-ref (json-ref package "versions") version)))
             (pointer (default-selection-pointer version record)))
        (when pointer (push (cons (car pair) pointer) previous-commands))))
    (json-object
     (cons "github_scan" (bool-json github-scan))
     (cons "repositories" (or policies (json-object)))
     (cons "previous" (cons :object (sort previous #'string< :key #'car)))
     (cons "previous_commands"
           (cons :object (sort previous-commands #'string< :key #'car)))
     (cons "prior_channels"
           (or (json-ref state "repositories") (json-object))))))

(defun selection-policy-for-record (record context)
  (json-ref (json-ref context "repositories") (record-source-repository record)))

(defun selection-channel-for-record (record context)
  (let* ((repository (record-source-repository record))
         (tag (plist-ref record :tag))
         (policy (selection-policy-for-record record context))
         (live (json-ref (json-ref policy "releases") tag))
         (prior (json-ref (json-ref (json-ref context "prior_channels")
                                   repository) tag)))
    (cond
      ;; Even a partially failed request must not erase a known exclusion.
      ((and (equal live "unknown")
            (member prior '("prerelease" "draft") :test #'equal)) prior)
      ((member live '("prerelease" "draft" "unknown") :test #'equal) live)
      ((and (equal live "stable")
            (equal (json-ref policy "release_status") "available")) "stable")
      ((and (equal (json-ref policy "release_status") "available")
            (member prior '("prerelease" "draft") :test #'equal)) prior)
      ((equal (json-ref policy "release_status") "available") "tag-only")
      ((stringp prior) prior)
      ((and (null policy)
            (or (not (eq (json-ref context "github_scan") t))
                (equal (plist-ref record :source-ref) "local")))
       "tag-only")
      (t "unknown"))))

(defun selection-repository-matches-p (record entry)
  ;; Reports and previous pointers retain GitHub's original spelling.
  (let ((repository (json-ref entry "repository")))
    (and (stringp repository)
         (equal (normalize-slug repository) (record-source-repository record)))))

(defun selection-failed-record-p (record failures)
  (some (lambda (failure)
          (or (equal (json-ref failure "task_id") (record-cache-key record))
              (and (selection-repository-matches-p record failure)
                   (or (equal (json-ref failure "version_id")
                              (plist-ref record :version-id))
                       (equal (json-ref failure "ref") (plist-ref record :tag))))))
        failures))

(defun default-record-newer-p (left right)
  (let ((order (compare-default-version-release left right)))
    (if (zerop order)
        ;; Equal numeric spellings/build metadata must not depend on API order.
        (string< (record-cache-key left) (record-cache-key right))
        (> order 0))))

(defun previous-default-record (name records context)
  (let ((previous (json-ref (json-ref context "previous") name)))
    (find-if
     (lambda (record)
       (and (equal (plist-ref record :version-id)
                   (json-ref previous "version_id"))
            (selection-repository-matches-p record previous)
            (equal (or (plist-ref record :source-commit) :null)
                   (or (json-ref previous "commit") :null))))
     records)))

(defun select-package-default (name records context failures)
  (let* ((eligible
           (remove-if-not
            (lambda (record)
              (and (member (selection-channel-for-record record context)
                           '("stable" "tag-only") :test #'equal)
                   (not (selection-failed-record-p record failures))))
            records))
         (previous (previous-default-record name eligible context))
         (latest
           (find-if
            (lambda (record)
              (let ((policy (selection-policy-for-record record context)))
                (and (equal (json-ref policy "status") "latest")
                     (equal (plist-ref record :tag)
                            (json-ref policy "latest_tag"))
                     (equal (selection-channel-for-record record context)
                            "stable"))))
            eligible))
         (unavailable
           (some (lambda (record)
                   (let ((policy (selection-policy-for-record record context)))
                     (or (equal (json-ref policy "status") "unavailable")
                         (and (null policy)
                              (eq (json-ref context "github_scan") t)
                              (not (equal (plist-ref record :source-ref) "local"))))))
                 records))
         (pending-latest
           (some (lambda (record)
                   (equal (json-ref (selection-policy-for-record record context)
                                    "status") "latest"))
                 records)))
    (cond
      (latest (values latest nil))
      (unavailable
       (values previous
               "release policy unavailable; preserving only a verified previous default"))
      (pending-latest
       (values previous
               "GitHub Latest is not an accepted, currently passing stable version; retaining the previous valid default"))
      (t (values (first (sort (copy-list eligible) #'default-record-newer-p))
                 (unless eligible "no eligible non-prerelease default; specify an explicit version"))))))

(defun default-selection-state (records context generated-at)
  (let ((repositories (make-hash-table :test #'equal)))
    (labels ((put-channel (repository tag channel)
               (when (and (stringp repository) (stringp tag) (stringp channel))
                 (let ((channels
                         (or (gethash repository repositories)
                             (setf (gethash repository repositories)
                                   (make-hash-table :test #'equal)))))
                   ;; Unknown metadata is not evidence that a known pre/draft
                   ;; became stable, including tags not yet accepted by Index.
                   (unless (and (equal channel "unknown")
                                (member (gethash tag channels)
                                        '("prerelease" "draft") :test #'equal))
                     (setf (gethash tag channels) channel))))))
      (dolist (repo (json-object-alist (json-ref context "prior_channels")))
        (dolist (entry (json-object-alist (cdr repo)))
          (put-channel (car repo) (car entry) (cdr entry))))
      (dolist (repo (json-object-alist (json-ref context "repositories")))
        (dolist (entry (json-object-alist (json-ref (cdr repo) "releases")))
          (when (or (not (equal (cdr entry) "stable"))
                    (equal (json-ref (cdr repo) "release_status") "available"))
            (put-channel (car repo) (car entry) (cdr entry)))))
      (dolist (record records)
        (put-channel (record-source-repository record) (plist-ref record :tag)
                     (selection-channel-for-record record context))))
    (json-object
     (cons "schema_version" *default-selection-schema*)
     (cons "generated_at" generated-at)
     (cons "repositories"
           (sorted-object-from-hash
            repositories
            (lambda (channels) (sorted-object-from-hash channels #'identity)))))))

(defun command-default-selection-context (name command records context)
  ;; A historical command is not an alias for a renamed command. If the known
  ;; Latest supplies a different command, fall back within this command's own
  ;; eligible versions. Unknown/unaccepted Latest still requires a valid prior.
  (json-object
   (cons "github_scan" (json-ref context "github_scan"))
   (cons "prior_channels" (json-ref context "prior_channels"))
   (cons "previous"
         (json-object
          (cons name (or (json-ref (json-ref context "previous_commands") command)
                         (json-ref (json-ref context "previous") name)))))
   (cons "repositories"
         (cons :object
               (mapcar
                (lambda (pair)
                  (let ((policy (cdr pair)))
                    (cons
                     (car pair)
                     (if (and (equal (json-ref policy "status") "latest")
                              (some (lambda (record)
                                      (and (equal (record-source-repository record) (car pair))
                                           (equal (plist-ref record :tag)
                                                  (json-ref policy "latest_tag"))
                                           (not (equal (plist-ref record :command-name) command))))
                                    records))
                         (github-release-policy "none" nil
                                                (json-ref policy "release_status")
                                                (json-ref policy "releases"))
                         policy))))
                (json-object-alist (json-ref context "repositories")))))))

(defun apply-default-selection (packages commands context failures)
  (let ((warnings nil))
    (dolist (name (sort (loop for name being the hash-keys of packages collect name)
                       #'string<))
      (let* ((entry (gethash name packages))
             (records (hash-values (getf entry :versions))))
        (multiple-value-bind (selected warning)
            (select-package-default name records context failures)
          (setf (getf entry :latest) (and selected (plist-ref selected :version-id)))
          (when selected
            (setf (getf entry :command-name) (plist-ref selected :command-name)))
          (when warning
            (push (warning-record (getf entry :repository-url) nil
                                  (format nil "~A: ~A" name warning)) warnings)))))
    (maphash
     (lambda (command entry)
       (let* ((name (getf entry :package))
              (package (gethash name packages))
              (versions (getf package :versions))
              (primary (gethash (getf package :latest) versions))
              (selected
                ;; A fallback to an earlier package default must also govern
                ;; its command, even when a failed Latest renamed the command.
                (if (and primary (equal command (getf primary :command-name)))
                    primary
                    (let ((records (hash-values versions)))
                      (select-package-default
                       name
                       (remove-if-not (lambda (r) (equal (getf r :command-name) command))
                                      records)
                       (command-default-selection-context name command records context)
                       failures)))))
         (setf (getf entry :version) (and selected (plist-ref selected :version-id)))))
     commands)
    (nreverse warnings)))

(defun record-cache-key (record)
  (format nil "~A|~A"
          (normalize-slug (or (plist-ref record :source-repository)
                              (plist-ref record :repository-slug)
                              ""))
          (plist-ref record :version-id)))

(defun previous-record-map (records)
  (let ((table (make-hash-table :test #'equal)))
    (dolist (record records)
      (setf (gethash (record-cache-key record) table) record))
    table))

(defun record-source-repository (record)
  (normalize-slug (or (plist-ref record :source-repository)
                      (plist-ref record :repository-slug)
                      "")))

(defun record-key-set (records)
  (let ((table (make-hash-table :test #'equal)))
    (dolist (record records)
      (setf (gethash (record-cache-key record) table) t))
    table))

(defun missing-record-warning (record)
  (warning-record
   (or (plist-ref record :source-repository)
       (plist-ref record :repository-slug)
       "unknown")
   (plist-ref record :source-ref)
   (format nil
           "previous index record ~A is missing from the current scan; preserved until explicitly rejected"
           (or (plist-ref record :version-id) "unknown"))))

(defun preserve-missing-previous-records (records previous-records warnings rejected-map)
  (let ((current-keys (record-key-set records))
        (preserved nil)
        (new-warnings nil))
    (dolist (record previous-records)
      (let ((key (record-cache-key record)))
        (unless (gethash key current-keys)
          (setf (gethash key current-keys) t)
          (push record preserved)
          (unless (rejected-release-for-record record rejected-map)
            (push (missing-record-warning record) new-warnings)))))
    (when preserved
      (format t "[taffish-index] preserved ~D cached records missing from current scan~%"
              (length preserved))
      (finish-output))
    (values (append records (nreverse preserved))
            (append warnings (nreverse new-warnings)))))

(defun meta-override-key (repository version-id)
  (format nil "~A|~A" (normalize-slug repository) version-id))

(defun upstream-override-section-p (section-name)
  (string-suffix-p ".upstream" section-name :test #'char-equal))

(defun upstream-override-parent-section (section-name)
  (strip-suffix ".upstream" section-name :test #'char-equal))

(defun override-upstream-section (toml section-name)
  (gethash (format nil "~A.upstream" section-name) toml))

(defun upstream-attribution-override-field-p (field)
  (member field '("license" "citation" "doi" "pmid") :test #'string-equal))

(defun parse-upstream-attribution-override (section field-prefix)
  (when section
    (maphash
     (lambda (key value)
       (declare (ignore value))
       (unless (upstream-attribution-override-field-p key)
         (error "~A.~A is not supported; metadata overrides may only supplement upstream license/citation/doi/pmid"
                field-prefix
                key)))
     section)
    (parse-upstream-table section field-prefix)))

(defun validate-meta-override-sections (toml)
  (maphash
   (lambda (section-name section)
     (declare (ignore section))
     (when (and (upstream-override-section-p section-name)
                (not (gethash (upstream-override-parent-section section-name) toml)))
       (error "[~A] must have a matching [~A] section"
              section-name
              (upstream-override-parent-section section-name))))
   toml))

(defun read-metadata-overrides (path)
  (let ((table (make-hash-table :test #'equal)))
    (when (and path (file-exists-p path))
      (let ((toml (parse-taffish-toml-string (read-string-file path))))
        (validate-meta-override-sections toml)
        (maphash
         (lambda (section-name section)
           (unless (upstream-override-section-p section-name)
             (let* ((repository
                      (ensure-string-field
                       (gethash "repository" section)
                       (format nil "[~A].repository" section-name)))
                    (version-id
                      (ensure-string-field
                       (gethash "version_id" section)
                       (format nil "[~A].version_id" section-name)))
                    (meta (parse-meta-table section
                                            (format nil "[~A]" section-name)))
                    (upstream-section (override-upstream-section toml section-name))
                    (upstream (parse-upstream-attribution-override
                               upstream-section
                               (format nil "[~A.upstream]" section-name))))
               (unless (or meta upstream)
                 (error "[~A] must define at least one meta field or an upstream override"
                        section-name))
               (setf (gethash (meta-override-key repository version-id) table)
                     (list :meta meta :upstream upstream)))))
         toml)))
    table))

(defun read-meta-overrides (path)
  (read-metadata-overrides path))

(defun read-rejected-releases (path)
  (let ((table (make-hash-table :test #'equal)))
    (when (and path (file-exists-p path))
      (let ((toml (parse-taffish-toml-string (read-string-file path))))
        (maphash
         (lambda (section-name section)
           (let* ((repository
                    (ensure-string-field
                     (gethash "repository" section)
                     (format nil "[~A].repository" section-name)))
                  (version-id
                    (ensure-string-field
                     (gethash "version_id" section)
                     (format nil "[~A].version_id" section-name)))
                  (reason
                    (ensure-string-field
                     (gethash "reason" section)
                     (format nil "[~A].reason" section-name)))
                  (ref (gethash "ref" section))
                  (replacement (gethash "replacement" section)))
             (when (and ref (not (stringp ref)))
               (error "[~A].ref must be a string" section-name))
             (when (and replacement (not (stringp replacement)))
               (error "[~A].replacement must be a string" section-name))
             (setf (gethash (meta-override-key repository version-id) table)
                   (list :repository (normalize-slug repository)
                         :version-id version-id
                         :ref ref
                         :reason reason
                         :replacement replacement))))
         toml)))
    table))

(defun merge-meta (base override)
  (if override
      (copy-record-set
       (or base nil)
       :domain (or (plist-ref override :domain)
                   (and base (plist-ref base :domain)))
       :categories (or (plist-ref override :categories)
                       (and base (plist-ref base :categories)))
       :keywords (or (plist-ref override :keywords)
                     (and base (plist-ref base :keywords)))
       :description (or (plist-ref override :description)
                        (and base (plist-ref base :description))))
      base))

(defun merge-upstream (base override)
  (if override
      (let ((out (copy-list base)))
        (dolist (field *upstream-json-fields* out)
          (let* ((plist-key (cdr field))
                 (value (plist-ref override plist-key)))
            (when value
              (setf (getf out plist-key) value)))))
      base))

(defun apply-metadata-overrides-to-records (records overrides)
  (mapcar
   (lambda (record)
     (let ((override (gethash (record-cache-key record) overrides)))
       (if override
           (let ((upstream-override (plist-ref override :upstream))
                 (upstream (plist-ref record :upstream)))
             (when (and upstream-override (not upstream))
               (error "metadata override for ~A defines upstream attribution fields, but the record has no upstream to merge"
                      (record-cache-key record)))
             (copy-record-set
              record
              :meta (merge-meta (plist-ref record :meta)
                                (plist-ref override :meta))
              :upstream (merge-upstream upstream upstream-override)))
           record)))
   records))

(defun apply-meta-overrides-to-records (records overrides)
  (apply-metadata-overrides-to-records records overrides))

(defun same-source-commit-p (previous candidate)
  (and previous
       (stringp (plist-ref previous :source-commit))
       (stringp (plist-ref candidate :source-commit))
       (string= (plist-ref previous :source-commit)
                (plist-ref candidate :source-commit))))

(defun changed-source-commit-p (previous candidate)
  (and previous
       (stringp (plist-ref previous :source-commit))
       (stringp (plist-ref candidate :source-commit))
       (not (string= (plist-ref previous :source-commit)
                     (plist-ref candidate :source-commit)))))

(defun verified-release-paths (records)
  "Reuse only immutable file existence facts, never a TOML or release policy."
  (let ((paths (make-hash-table :test #'equal)))
    (dolist (record records paths)
      (let ((repo (plist-ref record :source-repository))
            (sha (plist-ref record :source-commit))
            (ref (plist-ref record :source-ref))
            (trust (plist-ref record :trust)))
        (when (and (stringp repo) (github-commit-sha-p sha)
                   (release-tag-name-p ref) (equal ref (plist-ref record :tag))
                   (equal ref (format nil "v~A" (plist-ref record :version-id)))
                   (equal (plist-ref trust :source) "taffish-index")
                   (member (plist-ref trust :status) '("passed" "not_applicable")
                           :test #'equal))
          (dolist (path (list (plist-ref record :main) (plist-ref record :help)
                              (plist-ref (plist-ref record :container) :dockerfile)))
            (when (project-relative-path-p path)
              (setf (gethash (list repo sha path) paths) t))))))))

(defun add-unique-string (value list)
  (if (or (blank-string-p value)
          (member value list :test #'string=))
      list
      (cons value list)))

(defun line-after-prefix (line prefix)
  (let ((clean (trim-string line)))
    (when (string-prefix-p prefix clean :test #'char-equal)
      (trim-string (subseq clean (length prefix))))))

(defun sha-from-name-line (line)
  (let ((pos (search "@sha256:" line :test #'char-equal)))
    (when pos
      (subseq line (1+ pos)))))

(defun known-platform-component-p (value)
  (and (stringp value)
       (not (blank-string-p value))
       (not (string-equal "unknown" (trim-string value)))))

(defun known-platform-string-p (platform)
  (let ((parts (and (stringp platform) (split-string platform #\/))))
    (and (>= (length parts) 2)
         (known-platform-component-p (first parts))
         (known-platform-component-p (second parts)))))

(defun platform-from-json (platform)
  (let ((os (json-ref platform "os"))
        (arch (json-ref platform "architecture"))
        (variant (json-ref platform "variant")))
    (when (and (known-platform-component-p os)
               (known-platform-component-p arch))
      (if (known-platform-component-p variant)
          (format nil "~A/~A/~A" os arch variant)
          (format nil "~A/~A" os arch)))))

(defun parse-image-raw-platforms (raw)
  (let ((platforms nil)
        (platform-digests nil))
    (handler-case
        (let* ((json (parse-json raw))
               (manifests (json-ref json "manifests")))
          (dolist (manifest (json-array-values manifests))
            (let* ((platform (platform-from-json (json-ref manifest "platform")))
                   (digest (json-ref manifest "digest")))
              (when platform
                (setf platforms (add-unique-string platform platforms))
                (when (stringp digest)
                  (push (cons platform digest) platform-digests))))))
      (error () nil))
    (values (nreverse platforms)
            (nreverse platform-digests))))

(defun parse-image-inspect-text (text)
  (let ((digest nil)
        (platforms nil)
        (platform-digests nil)
        (current-digest nil))
    (with-input-from-string (in text)
      (loop for line = (read-line in nil nil)
            while line do
        (let ((clean (trim-string line)))
          (cond
            ((and (null digest)
                  (line-after-prefix clean "Digest:"))
             (setf digest (line-after-prefix clean "Digest:")))
            ((line-after-prefix clean "Name:")
             (setf current-digest
                   (sha-from-name-line (line-after-prefix clean "Name:"))))
            ((line-after-prefix clean "Platform:")
             (let ((platform (line-after-prefix clean "Platform:")))
               (when (known-platform-string-p platform)
                 (setf platforms (add-unique-string platform platforms))
                 (when current-digest
                   (push (cons platform current-digest) platform-digests)))))))))
    (values digest (nreverse platforms) (nreverse platform-digests))))

(defun sha256-digest-p (value)
  (and (stringp value)
       (= (length value) 71)
       (string-prefix-p "sha256:" value)
       (every (lambda (character) (digit-char-p character 16))
              (subseq value 7))))

(defun image-repository-reference (image)
  (let ((at (position #\@ image :from-end t)))
    (if at
        (subseq image 0 at)
        (let ((colon (position #\: image :from-end t))
              (slash (position #\/ image :from-end t)))
          (if (and colon (or (null slash) (> colon slash)))
              (subseq image 0 colon)
              image)))))

(defun immutable-image-reference (image digest)
  (unless (and (stringp image) (stringp digest)
               (string-prefix-p "sha256:" digest))
    (error "cannot create immutable image reference from ~S and ~S"
           image digest))
  (format nil "~A@~A" (image-repository-reference image) digest))

(defun inspect-container-image (image)
  (unless (program-available-p "docker")
    (gate-error "digest" "docker is required to inspect container image digests"))
  (multiple-value-bind (ok text err code)
      (run-command "docker" (list "buildx" "imagetools" "inspect" image))
    (unless ok
      (gate-error "digest" "failed to inspect image ~A: ~A~A"
                  image err (if (integerp code) (format nil " (exit ~A)" code) "")))
    (multiple-value-bind (digest platforms platform-digests)
        (parse-image-inspect-text text)
      (unless (sha256-digest-p digest)
        (gate-error "digest" "failed to determine digest for image ~A" image))
      ;; Never combine platform entries from two resolutions of a mutable tag.
      (multiple-value-bind (raw-ok raw-out raw-err raw-code)
          (run-command "docker" (list "buildx" "imagetools" "inspect" "--raw"
                                      (immutable-image-reference image digest)))
        (declare (ignore raw-err raw-code))
        (when raw-ok
          (multiple-value-bind (raw-platforms raw-platform-digests)
              (parse-image-raw-platforms raw-out)
            (dolist (platform raw-platforms)
              (setf platforms (add-unique-string platform platforms)))
            (dolist (pair raw-platform-digests)
              (unless (assoc (car pair) platform-digests :test #'string=)
                (push pair platform-digests))))))
      (unless platforms
        (error 'index-gate-error :stage "platforms" :digest digest
               :message (format nil "failed to determine platforms for image ~A" image)))
      (list :digest digest
            :platforms (sort (copy-list platforms) #'string<)
            :platform-digests platform-digests))))

(defun shell-single-quote (string)
  (with-output-to-string (out)
    (write-char #\' out)
    (loop for char across string do
      (if (char= char #\')
          (write-string "'\\''" out)
          (write-char char out)))
    (write-char #\' out)))

(defun smoke-image-ref (backend image)
  (if (and (string= backend "apptainer")
           (not (or (string-prefix-p "docker://" image)
                    (string-prefix-p "oras://" image)
                    (string-prefix-p "library://" image))))
      (format nil "docker://~A" image)
      image))

(defun smoke-command-argv (backend image timeout command)
  (let ((timeout-string (write-to-string timeout)))
    (unless (program-available-p "timeout")
      (gate-error "smoke" "timeout command is required to run smoke tests"))
    (cond
      ((member backend '("docker" "podman") :test #'string=)
       (unless (program-available-p backend)
         (gate-error "smoke" "~A is not available on this runner" backend))
       (values "timeout"
               (list timeout-string backend "run" "--rm" "--network" "none"
                     "--entrypoint" "sh" image "-c" command)))
      ((string= backend "apptainer")
       (unless (program-available-p "apptainer")
         (gate-error "smoke" "apptainer is not available on this runner"))
       (values "timeout"
               (list timeout-string "apptainer" "exec" "--cleanenv" "--containall"
                     (smoke-image-ref backend image) "sh" "-c" command)))
      (t
       (gate-error "smoke" "unsupported smoke backend: ~A" backend)))))

(defun run-smoke-shell-command (backend image timeout command)
  (multiple-value-bind (program args)
      (smoke-command-argv backend image timeout command)
    (multiple-value-bind (ok out err code)
        (run-command program args)
      (unless ok
        (gate-error "smoke"
                    "smoke command failed (~A, exit ~A): ~A~%stdout: ~A~%stderr: ~A"
                    backend code command
                    (limit-string out 600)
                    (limit-string err 600))))))

(defun run-smoke-tests (record checked-at)
  (let* ((container (plist-ref record :container))
         (image (plist-ref container :image))
         (smoke (plist-ref record :smoke))
         (backend (plist-ref smoke :backend))
         (timeout (plist-ref smoke :timeout)))
    (unless (stringp image)
      (gate-error "container" "[container].image is required for smoke-gated indexing"))
    (unless smoke
      (gate-error "smoke" "[smoke] is required for containerized app indexing"))
    (dolist (executable (plist-ref smoke :exist))
      (run-smoke-shell-command
       backend image timeout
       (format nil "command -v ~A >/dev/null" (shell-single-quote executable))))
    (dolist (command (plist-ref smoke :test))
      (run-smoke-shell-command backend image timeout command))
    (copy-record-set
     record
     :smoke (copy-record-set smoke
                             :status "passed"
                             :checked-at checked-at
                             :backend-used backend)
     :trust (list :status "passed"
                  :checked-at checked-at
                  :policy "taffish.index/trust-v1"
                  :source "taffish-index"))))

(defun enrich-record (record checked-at)
  (let ((container (plist-ref record :container)))
    (if container
        (let ((image (plist-ref container :image)))
          (unless (stringp image)
            (gate-error "container"
                        "[container].image is required for smoke-gated indexing"))
          (unless (plist-ref record :smoke)
            (gate-error "smoke"
                        "[smoke] is required for containerized app indexing"))
          (let* ((inspection (inspect-container-image image))
                 (updated-container
                   (copy-record-set container
                                    :digest (plist-ref inspection :digest)
                                    :platforms (plist-ref inspection :platforms)
                                    :platform-digests
                                    (plist-ref inspection :platform-digests))))
            (run-smoke-tests
             (copy-record-set record :container updated-container)
             checked-at)))
        (copy-record-set
         record
         :trust (list :status "not_applicable"
                      :checked-at checked-at
                      :policy "taffish.index/trust-v1"
                      :source "taffish-index")))))

(defun failure-record (record stage message)
  (let ((container (plist-ref record :container)))
    (json-object
     (cons "repository" (or (plist-ref record :source-repository)
                            (plist-ref record :repository-slug)
                            :null))
     (cons "ref" (or (plist-ref record :source-ref) :null))
     (cons "version_id" (or (plist-ref record :version-id) :null))
     (cons "stage" stage)
     (cons "message" message)
     (cons "image" (or (plist-ref container :image) :null)))))

(defun rejected-release-for-record (record rejected-map)
  (let ((entry (and rejected-map
                    (gethash (record-cache-key record) rejected-map))))
    (when entry
      (let ((ref (plist-ref entry :ref)))
        (when (or (not ref)
                  (string= ref (or (plist-ref record :source-ref) "")))
          entry)))))

(defun rejected-record (record rejection)
  (let ((container (plist-ref record :container)))
    (json-object
     (cons "repository" (or (plist-ref record :source-repository)
                            (plist-ref record :repository-slug)
                            :null))
     (cons "ref" (or (plist-ref record :source-ref) :null))
     (cons "version_id" (or (plist-ref record :version-id) :null))
     (cons "reason" (or (plist-ref rejection :reason) :null))
     (cons "replacement" (or (plist-ref rejection :replacement) :null))
     (cons "image" (or (plist-ref container :image) :null)))))

(defun warning-report-json (warning)
  (warning-json warning))

(defun build-report-json
    (failures warnings
     &key rejected
       (advisory-failures nil advisory-failures-supplied-p)
       (latest-advisory-failures
         nil latest-advisory-failures-supplied-p)
       (historical-advisory-failures
         nil historical-advisory-failures-supplied-p)
       (policy nil policy-supplied-p)
       organization generated-at)
  (apply
   #'json-object
   (append
    (list
     (cons "schema_version" "taffish.index.report/v1")
     (cons "generated_at" generated-at)
     (cons "organization" (or organization :null)))
    (when policy-supplied-p
      (list (cons "policy" (or policy :null))))
    (list
     (cons "counts"
           (apply
            #'json-object
            (append
             (list (cons "failed" (length failures)))
             (when advisory-failures-supplied-p
               (list (cons "advisory_failed"
                           (length advisory-failures))))
             (when latest-advisory-failures-supplied-p
               (list (cons "latest_advisory_failed"
                           (length latest-advisory-failures))))
             (when historical-advisory-failures-supplied-p
               (list (cons "historical_advisory_failed"
                           (length historical-advisory-failures))))
             (list (cons "rejected" (length rejected))
                   (cons "warnings" (length warnings))))))
     (cons "failed" (cons :array failures)))
    (when advisory-failures-supplied-p
      (list (cons "advisory_failed" (cons :array advisory-failures))))
    (when latest-advisory-failures-supplied-p
      (list (cons "latest_advisory_failed"
                  (cons :array latest-advisory-failures))))
    (when historical-advisory-failures-supplied-p
      (list (cons "historical_advisory_failed"
                  (cons :array historical-advisory-failures))))
    (list
     (cons "rejected" (cons :array rejected))
     (cons "warnings" (cons :array (mapcar #'warning-report-json warnings)))))))

(defun record-progress-label (record)
  (format nil "~A ~A"
          (or (plist-ref record :name) "?")
          (or (plist-ref record :version-id) "?")))

(defun log-record-progress (index total action record)
  (format t "[taffish-index] [~D/~D] ~A ~A~%"
          index total action (record-progress-label record))
  (finish-output))

(defun unreadable-source-failures (tags previous-map rejected-map &optional observations)
  "The tags API can prove drift even when the new commit cannot be parsed."
  (let ((failures (make-hash-table :test #'equal)))
    (dolist (tag tags failures)
      (let* ((key (meta-override-key (getf tag :repository) (getf tag :version-id)))
             (old (gethash key previous-map))
             (observed (and observations (gethash key observations)))
             (baseline (or (getf old :source-commit) (json-ref observed "source_commit")))
             (record (or old (list :source-repository (getf tag :repository)
                                   :version-id (getf tag :version-id)
                                   :source-ref (getf tag :ref)))))
        (when (and (stringp baseline) (not (equal baseline (getf tag :commit)))
                   (not (rejected-release-for-record record rejected-map)))
          (setf (gethash key failures)
                (failure-record record "source"
                                (format nil "immutable release source changed: previous ~A, current ~A"
                                        baseline (getf tag :commit)))))))))

(defun process-records (records previous-map &key rejected-map force-recheck checked-at
                                                 source-failures)
  (let ((accepted nil)
        (failures (when source-failures (hash-values source-failures)))
        (rejected nil)
        (total (length records))
        (index 0))
    (dolist (record records)
      (incf index)
      (let ((previous (gethash (record-cache-key record) previous-map))
            (rejection (rejected-release-for-record record rejected-map)))
        (cond
          (rejection
           (log-record-progress index total "reject" record)
           (push (rejected-record record rejection) rejected))
          ((and source-failures (gethash (record-cache-key record) source-failures))
           (when previous (push previous accepted)))
          ((changed-source-commit-p previous record)
           (log-record-progress index total "changed-source" record)
           ;; Keep the accepted snapshot so the immutable-source mismatch
           ;; remains detectable on later runs instead of becoming "new".
           (push previous accepted)
           (push (failure-record
                  record
                  "source"
                  (format nil "release ref changed commit: previous ~A, current ~A"
                          (plist-ref previous :source-commit)
                          (plist-ref record :source-commit)))
                 failures))
          ((and previous
                (not force-recheck)
                (same-source-commit-p previous record))
           (log-record-progress index total "reuse" record)
           (push (cached-accepted-record record previous)
                 accepted))
          (t
           (log-record-progress index total "gate" record)
           (handler-case
               (push (enrich-record record checked-at) accepted)
             (index-gate-error (c)
               (log-record-progress index total "gate-failed" record)
               (push (failure-record record
                                     (gate-error-stage c)
                                     (gate-error-message c))
                     failures))
             (error (c)
               (log-record-progress index total "gate-error" record)
               (push (failure-record record "gate" (format nil "~A" c))
                     failures)))))))
    (values (nreverse accepted) (nreverse failures) (nreverse rejected))))

(defun build-index-json
    (records warnings &key organization failures-count rejected-count
                           (advisory-failed-count nil
                                                  advisory-failed-count-supplied-p)
                           (latest-advisory-failed-count
                             nil latest-advisory-failed-count-supplied-p)
                           (historical-advisory-failed-count
                             nil historical-advisory-failed-count-supplied-p)
                           generated-at default-selection default-selection-failures)
  (let ((packages (make-hash-table :test #'equal))
        (commands (make-hash-table :test #'equal))
        (repositories (make-hash-table :test #'equal)))
    (dolist (record (sort-records records))
      (register-record record packages commands repositories))
    (setf warnings
          (append warnings (apply-default-selection
                            packages commands default-selection
                            default-selection-failures)))
    (values
     (json-object
      (cons "schema_version" *schema-version*)
      (cons "generated_at" (or generated-at (utc-timestamp)))
      (cons "organization" (or organization :null))
      (cons "counts"
            (apply
             #'json-object
             (append
              (list
               (cons "packages" (hash-table-count packages))
               (cons "versions" (length records))
               (cons "commands" (hash-table-count commands))
               (cons "repositories" (hash-table-count repositories))
               (cons "warnings" (length warnings))
               (cons "failed" (or failures-count 0)))
              (when advisory-failed-count-supplied-p
                (list (cons "advisory_failed"
                            (or advisory-failed-count 0))))
              (when latest-advisory-failed-count-supplied-p
                (list (cons "latest_advisory_failed"
                            (or latest-advisory-failed-count 0))))
              (when historical-advisory-failed-count-supplied-p
                (list (cons "historical_advisory_failed"
                            (or historical-advisory-failed-count 0))))
              (list (cons "rejected" (or rejected-count 0))))))
      (cons "packages" (sorted-object-from-hash packages #'package-entry-json))
      (cons "commands" (sorted-object-from-hash commands #'command-entry-json))
      (cons "repositories" (sorted-object-from-hash repositories #'repository-entry-json))
      (cons "warnings" (cons :array (mapcar #'warning-json warnings))))
     warnings
     (default-selection-state records default-selection
                              (or generated-at (utc-timestamp))))))

(defun write-report-files (output-dir report generated-at)
  (let ((reports-dir (merge-pathnames "reports/" output-dir))
        (timestamp-name (format nil "~A.json" (timestamp-for-filename generated-at))))
    (write-json-file (merge-pathnames "latest.json" reports-dir) report)
    (write-json-file (merge-pathnames timestamp-name reports-dir) report)))

(defun write-split-index-files (output-dir index-json)
  (let ((packages (json-ref index-json "packages"))
        (commands (json-ref index-json "commands")))
    (write-json-file (merge-pathnames "index.json" output-dir) index-json)
    (when (json-object-p packages)
      (dolist (pair (cdr packages))
        (write-json-file
         (merge-pathnames (format nil "packages/~A.json" (car pair)) output-dir)
         (cdr pair))))
    (when (json-object-p commands)
      (dolist (pair (cdr commands))
        (write-json-file
         (merge-pathnames (format nil "commands/~A.json" (car pair)) output-dir)
         (cdr pair))))))

(defun build-index (&key org local-repos output-dir include-default-branch
                      include-archived include-forks force-recheck
                      (jobs *default-index-jobs*)
                      metadata-overrides-file meta-overrides-file
                      rejected-releases-file)
  (when (or (probe-file (merge-pathnames "gate-state.json"
                                         (uiop:ensure-directory-pathname output-dir)))
            (probe-file (merge-pathnames "interface-state.json"
                                         (uiop:ensure-directory-pathname output-dir)))
            (json-ref (read-optional-index-object output-dir "index.json") "interface_source")
            (json-ref (read-optional-index-object output-dir "reports/latest.json") "policy"))
    (error "staged output is reserved for scripts/index-phase.lisp (gate-state.json). Use --output build/local-index."))
  (let* ((output (uiop:ensure-directory-pathname output-dir))
         (previous-index (read-optional-index-object output "index.json"))
         (previous-records (read-previous-index output previous-index))
         (previous-map (previous-record-map previous-records))
         (metadata-overrides-file (or metadata-overrides-file
                                      meta-overrides-file))
         (metadata-overrides (read-metadata-overrides metadata-overrides-file))
         (rejected-releases (read-rejected-releases rejected-releases-file))
         (generated-at (utc-timestamp))
         (records nil)
         (unreadable-tags nil)
         (warnings nil)
         (release-policies nil))
    (dolist (local-repo local-repos)
      (handler-case
          (push (validate-local-project local-repo) records)
        (error (c)
          (push (warning-record local-repo nil (format nil "~A" c)) warnings))))
    (when org
      (multiple-value-bind (github-records github-warnings github-policies unreadable)
          (scan-github-organization org
                                    :include-default-branch include-default-branch
                                    :include-archived include-archived
                                    :include-forks include-forks
                                    :jobs jobs)
        (setf unreadable-tags unreadable
              release-policies github-policies
              records (append github-records records)
              warnings (append github-warnings warnings))))
    (setf records (apply-metadata-overrides-to-records records metadata-overrides))
    (multiple-value-setq (records warnings)
      (preserve-missing-previous-records records
                                         previous-records
                                         warnings
                                         rejected-releases))
    (multiple-value-bind (accepted-records failures rejected)
        (process-records (nreverse records) previous-map
                       :source-failures (unreadable-source-failures
                                         unreadable-tags previous-map rejected-releases)
                         :rejected-map rejected-releases
                         :force-recheck force-recheck
                         :checked-at generated-at)
      (multiple-value-bind (index final-warnings selection-state)
          (build-index-json accepted-records
                            (nreverse warnings)
                            :organization org
                            :failures-count (length failures)
                            :rejected-count (length rejected)
                            :generated-at generated-at
                            :default-selection-failures failures
                            :default-selection
                            (make-default-selection-context
                             output release-policies :github-scan org
                             :previous-index previous-index))
        (let ((report (build-report-json failures
                                        final-warnings
                                        :rejected rejected
                                        :organization org
                                        :generated-at generated-at)))
          (setf index (retain-published-interface-catalog index previous-index))
          (write-split-index-files output index)
          (write-report-files output report generated-at)
          (write-json-file (merge-pathnames "default-selection.json" output)
                           selection-state)
          ;; Retire only shards owned by the previous index. Never clear
          ;; unrelated files or historical reports in a local output tree.
          (dolist (group '("packages" "commands"))
            (dolist (pair (json-object-alist (json-ref previous-index group)))
              (let ((name (car pair)))
                (when (and (not (json-ref (json-ref index group) name))
                           (valid-project-name-p name))
                  (let ((path (merge-pathnames (format nil "~A/~A.json" group name) output)))
                    (when (file-exists-p path) (delete-file path)))))))
          index)))))
