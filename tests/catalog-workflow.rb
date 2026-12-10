# Offline workflow contract: the observer may report to the maintainer, never
# feed a candidate URL to the App publisher. Ruby's YAML parser is stdlib.
require 'yaml'
require 'open3'
require 'tempfile'

workflow = YAML.safe_load(File.read(File.join(__dir__, '../.github/workflows/build-index.yml')))
# Psych using YAML 1.1 parses the unquoted trigger key "on" as true.
events = workflow.fetch('on') { workflow.fetch(true) }
inputs = events.fetch('workflow_dispatch').fetch('inputs')
raise 'keep both the daily and manual triggers' unless events.keys.sort == %w[schedule workflow_dispatch]
{ 'catalog_only' => ['boolean', false], 'backfill_limit' => ['string', ''],
  'retry_failed' => ['boolean', false] }.each do |key, expected|
  raise "unexpected dispatch default/type for #{key}" unless inputs.fetch(key).values_at('type', 'default') == expected
end

app_mode = '${{ !inputs.catalog_only }}'
raise 'catalog-only dispatch must not share or cancel the App concurrency group' unless
  workflow.fetch('concurrency') == {
    'group' => "${{ inputs.catalog_only && 'taffish-index-catalog-only' || 'taffish-index' }}",
    'cancel-in-progress' => app_mode
  }

jobs = workflow.fetch('jobs')
raise 'workflow defaults must not grant write access' unless workflow.fetch('permissions').values.all? { |access| access == 'read' }
observer = jobs.fetch('interface-catalog')
# Schedule and default dispatch observe; backfill/retry skip the observer.
# Catalog-only always enters it, even when conflicting inputs need rejecting.
raise 'unexpected observer modes or dependencies' unless !observer.key?('needs') &&
  observer.fetch('if') == "github.event_name == 'schedule' || inputs.catalog_only || (!inputs.retry_failed && inputs.backfill_limit == '')"
raise 'observer must not have credentials for writing' unless
  observer.fetch('permissions') == { 'contents' => 'read' } && !observer.key?('env') && !observer.to_s.include?('secrets.')
steps = observer.fetch('steps')
guard = steps.first
raise 'reject mixed dispatch options before checking out or downloading anything' unless
  guard['if'] == "inputs.catalog_only && (inputs.retry_failed || inputs.backfill_limit != '')" &&
  !guard.key?('continue-on-error')
output, status = Open3.capture2e('bash', '-e', '-c', guard.fetch('run'))
raise 'mixed inputs must produce a hard error' unless !status.success? && output.include?('::error::')
checkout = steps.find { |s| s['uses'].to_s.start_with?('actions/checkout@') }
raise 'no persisted credentials' unless checkout.fetch('with').fetch('persist-credentials') == false
verify = steps.find { |s| s['id'] == 'verify' }
raise 'failed verifier must fail catalog-only runs, remain advisory on ordinary runs' unless
  verify.fetch('continue-on-error') == app_mode && !observer.key?('continue-on-error')
raise 'all modes must run the same verifier without masking its exit code' unless
  !verify.key?('if') &&
  verify.fetch('run').strip == 'python3 -B scripts/check-interface-catalog.py --output "$RUNNER_TEMP/interface-catalog-observation.json"'
upload = steps.find { |s| s['uses'].to_s.start_with?('actions/upload-artifact@') }
raise 'upload only the checked URL, only on success' unless
  upload.fetch('if') == "steps.verify.outcome == 'success'" &&
  upload.fetch('with').fetch('if-no-files-found') == 'error' &&
  upload.fetch('with').fetch('path') == '$' + '{{ runner.temp }}/interface-catalog-observation.json' &&
  upload.fetch('with').fetch('retention-days').between?(1, 7)
failure = steps.find { |s| s['if'] == "${{ !cancelled() && steps.verify.outcome == 'failure' }}" }
raise 'report a rejected catalog even after a hard step failure' unless
  failure && failure.dig('env', 'LEVEL') == "${{ inputs.catalog_only && 'error' || 'warning' }}"
%w[warning error].each do |level|
  Tempfile.create('catalog-summary') do |summary|
    env = { 'LEVEL' => level, 'GITHUB_STEP_SUMMARY' => summary.path }
    output, status = Open3.capture2e(env, 'bash', '-e', '-c', failure.fetch('run'))
    raise "missing #{level} annotation or failure summary" unless
      status.success? && output.start_with?("::#{level}::") && summary.read.include?('failed')
  end
end
app_jobs = jobs.reject { |name, _| name == 'interface-catalog' }
needs = { 'plan' => [], 'inspect' => %w[plan], 'smoke' => %w[inspect], 'aggregate' => %w[plan inspect smoke] }
raise 'unaccounted-for job could run during a catalog-only check' unless app_jobs.keys.sort == needs.keys.sort
app_jobs.each do |name, job|
  raise "#{name} may only run through the App plan" unless
    Array(job['needs']).sort == needs.fetch(name).sort && job['if'] == (name == 'plan' ? app_mode : nil)
  raise 'only aggregate can publish' unless (job.dig('permissions', 'contents') == 'write') == (name == 'aggregate')
  job.fetch('steps').each do |step|
    next unless step['uses'].to_s.start_with?('actions/download-artifact@')
    artifact = step.fetch('with').fetch('name')
    raise "#{name} may only download explicit App artifacts" unless artifact.start_with?('index-')
  end
end
puts 'OK: scheduled/default observation, isolated strict catalog-only dispatch, App-only backfill/retry'
