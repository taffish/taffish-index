# Offline workflow contract: the observer may report to the maintainer, never
# feed a candidate URL to the App publisher. Ruby's YAML parser is stdlib.
require 'yaml'
require 'open3'
require 'tempfile'
require 'json'
require 'time'

workflow = YAML.safe_load(File.read(File.join(__dir__, '../.github/workflows/build-index.yml')))
# Psych using YAML 1.1 parses the unquoted trigger key "on" as true.
events = workflow.fetch('on') { workflow.fetch(true) }
inputs = events.fetch('workflow_dispatch').fetch('inputs')
raise 'keep both the scheduled and manual triggers' unless events.keys.sort == %w[schedule workflow_dispatch]
raise 'check every four hours at minute 17' unless events.fetch('schedule') == [{ 'cron' => '17 1,5,9,13,17,21 * * *' }]
{ 'catalog_only' => ['boolean', false], 'backfill_limit' => ['string', ''],
  'retry_failed' => ['boolean', false] }.each do |key, expected|
  raise "unexpected dispatch default/type for #{key}" unless inputs.fetch(key).values_at('type', 'default') == expected
end

app_mode = '${{ !inputs.catalog_only }}'
raise 'only manual App updates may cancel a running App update' unless
  workflow.fetch('concurrency') == {
    'group' => "${{ inputs.catalog_only && 'taffish-index-catalog-only' || 'taffish-index' }}",
    'cancel-in-progress' => "${{ github.event_name == 'workflow_dispatch' && !inputs.catalog_only }}"
  }

jobs = workflow.fetch('jobs')
raise 'workflow defaults must not grant write access' unless workflow.fetch('permissions').values.all? { |access| access == 'read' }
interval = jobs.fetch('interval')
check = interval.fetch('steps').first
raise 'interval check must be read-only, independent of checkout and available to all modes' unless
  interval.fetch('permissions') == { 'contents' => 'read' } && interval.fetch('steps').size == 1 &&
  !interval.key?('if') && !interval.key?('needs') && !interval.key?('continue-on-error') &&
  !check.key?('if') && !check.key?('continue-on-error') && check['shell'] == 'bash' &&
  check['env'] == { 'GH_TOKEN' => '${{ github.token }}' } && check['id'] == 'interval' &&
  interval.fetch('outputs') == { 'due' => '${{ steps.interval.outputs.due }}' }

# Run the actual workflow step offline. The report commit, not its author date,
# a workflow conclusion, or the current checkout, determines the interval.
stubs = <<~'BASH'
  gh() {
    echo "report lookup" >&2
    [[ "$#" == 2 && "$1" == api && "$2" == 'repos/fixture/index/commits?sha=main&path=index/reports/latest.json&per_page=1' ]] || return 91
    [[ "$RESPONSE" != error ]] || return 7
    printf '%s\n' "$RESPONSE"
  }
  date() {
    [[ "$*" == '-u +%s' ]] || return 92
    echo "$NOW"
  }
BASH
now = Time.utc(2026, 12, 11, 12)
publication = lambda do |age|
  JSON.generate([{commit: {committer: {date: (now - age).iso8601}, author: {date: now.iso8601}}}])
end
[
  ['manual', 'error', true],
  ['first report', '[]', true],
  ['just published', publication.call(0), false],
  ['one second early', publication.call(71_999), false],
  ['exactly twenty hours', publication.call(72_000), true],
  ['one second later', publication.call(72_001), true],
  ['missed schedules', publication.call(172_800), true],
  ['future commit', publication.call(-1), nil],
  ['unavailable history', 'error', nil],
  ['empty response', '', nil],
  ['missing date', '[{"commit":{}}]', nil],
  ['invalid date', '[{"commit":{"committer":{"date":"bad"}}}]', nil],
  ['impossible date', '[{"commit":{"committer":{"date":"2026-02-31T01:01:01Z"}}}]', nil]
].each do |label, response, due|
  manual = label == 'manual'
  Tempfile.create('interval-output') do |result|
    Tempfile.create('interval-summary') do |summary|
      env = { 'GITHUB_EVENT_NAME' => manual ? 'workflow_dispatch' : 'schedule',
              'GITHUB_REPOSITORY' => 'fixture/index', 'NOW' => now.to_i.to_s, 'RESPONSE' => response,
              'GITHUB_OUTPUT' => result.path, 'GITHUB_STEP_SUMMARY' => summary.path }
      log, status = Open3.capture2e(env, 'bash', '-e', '-o', 'pipefail', '-c', stubs + check.fetch('run'))
      raise "#{label}: unexpected API access" unless log.scan('report lookup').size == (manual ? 0 : 1)
      if due.nil?
        raise "#{label}: must fail without a decision" unless !status.success? && result.read.empty? && log.include?('::error::')
      else
        reason = manual ? 'Manual dispatch' : (due ? 'Run update' : 'Skip update')
        raise "#{label}: wrong decision or summary: #{log}" unless
          status.success? && result.read == "due=#{due}\n" && summary.read.include?(reason)
      end
    end
  end
end

observer = jobs.fetch('interface-catalog')
# Schedule and default dispatch observe; backfill/retry skip the observer.
# Catalog-only always enters it, even when conflicting inputs need rejecting.
raise 'unexpected observer modes or dependencies' unless observer['needs'] == 'interval' &&
  observer.fetch('if') == "needs.interval.outputs.due == 'true' && (github.event_name == 'schedule' || inputs.catalog_only || (!inputs.retry_failed && inputs.backfill_limit == ''))"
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
app_jobs = jobs.reject { |name, _| %w[interface-catalog interval].include?(name) }
needs = { 'plan' => %w[interval], 'inspect' => %w[plan], 'smoke' => %w[inspect], 'aggregate' => %w[plan inspect smoke] }
plan_mode = "needs.interval.outputs.due == 'true' && !inputs.catalog_only"
raise 'unaccounted-for job could run during a catalog-only check' unless app_jobs.keys.sort == needs.keys.sort
app_jobs.each do |name, job|
  raise "#{name} may only run through the App plan" unless
    Array(job['needs']).sort == needs.fetch(name).sort && job['if'] == (name == 'plan' ? plan_mode : nil)
  raise 'only aggregate can publish' unless (job.dig('permissions', 'contents') == 'write') == (name == 'aggregate')
  job.fetch('steps').each do |step|
    next unless step['uses'].to_s.start_with?('actions/download-artifact@')
    artifact = step.fetch('with').fetch('name')
    raise "#{name} may only download explicit App artifacts" unless artifact.start_with?('index-')
  end
end
puts 'OK: 4h schedule, 20h interval, manual bypass, isolated catalog-only dispatch, App-only backfill/retry'
