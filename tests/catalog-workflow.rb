# Offline workflow contract: only verified, run-scoped artifacts feed the
# single writer. Ruby's YAML parser is stdlib.
require 'yaml'
require 'open3'
require 'tempfile'
require 'json'
require 'time'
require 'tmpdir'
require 'fileutils'
require 'shellwords'
require 'digest'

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
raise 'no request may cancel a running publisher' unless
  workflow.fetch('concurrency') == {
    'group' => "${{ inputs.catalog_only && 'taffish-index-catalog-only' || 'taffish-index' }}",
    'cancel-in-progress' => false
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
  ['normal scheduling jitter', publication.call(107_999), true],
  ['delay warning boundary', publication.call(108_000), true, true],
  ['missed schedules', publication.call(172_800), true, true],
  ['future commit', publication.call(-1), nil],
  ['unavailable history', 'error', nil],
  ['empty response', '', nil],
  ['missing date', '[{"commit":{}}]', nil],
  ['invalid date', '[{"commit":{"committer":{"date":"bad"}}}]', nil],
  ['impossible date', '[{"commit":{"committer":{"date":"2026-02-31T01:01:01Z"}}}]', nil]
].each do |label, response, due, delayed|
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
        text = summary.read
        raise "#{label}: wrong decision or summary: #{log}" unless
          status.success? && result.read == "due=#{due}\n" && text.include?(reason)
        raise "#{label}: wrong publication delay warning" unless
          log.include?('::warning::') == !!delayed && text.include?('30 hours') == !!delayed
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
  verify.fetch('run').include?('python3 -B scripts/check-interface-catalog.py --output') &&
  verify['run'].include?('args+=(--full)') && verify['run'].include?('sha256sum') &&
  verify.dig('env', 'TAFFISH_INTERFACE_REF') == "${{ vars.TAFFISH_INTERFACE_REF || 'main' }}" &&
  verify.dig('env', 'FULL') == "${{ inputs.catalog_only && 'true' || 'false' }}" &&
  observer.dig('outputs', 'digest') == '${{ steps.verify.outputs.digest }}'
upload = steps.find { |s| s['uses'].to_s.start_with?('actions/upload-artifact@') }
raise 'upload only a verified observation, only on success' unless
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
needs = { 'plan' => %w[interval], 'inspect' => %w[plan], 'smoke' => %w[inspect],
          'aggregate' => %w[interface-catalog plan inspect smoke], 'notify-hub' => %w[aggregate] }
aggregate_mode = "${{ !cancelled() && needs.plan.result == 'success' && " \
                 "((needs.plan.outputs.route == 'empty' && needs.inspect.result == 'skipped' && needs.smoke.result == 'skipped') || " \
                 "(needs.plan.outputs.route == 'matrix' && needs.inspect.result == 'success' && needs.smoke.result == 'success')) }}"
conditions = {
  'plan' => "needs.interval.outputs.due == 'true' && !inputs.catalog_only",
  'inspect' => "needs.plan.outputs.route == 'matrix'",
  'aggregate' => aggregate_mode,
  'notify-hub' => "${{ !cancelled() && needs.aggregate.result == 'success' && needs.aggregate.outputs.published_commit != '' && " \
                  "github.repository == 'taffish/taffish-index' && github.ref == 'refs/heads/main' && " \
                  "vars.HUB_REFRESH_APP_CLIENT_ID != '' }}"
}
raise 'unaccounted-for job could run during a catalog-only check' unless app_jobs.keys.sort == needs.keys.sort
app_jobs.each do |name, job|
  raise "#{name} may only run through the App plan" unless
    Array(job['needs']).sort == needs.fetch(name).sort && job['if'].to_s.split.join(' ') == conditions[name].to_s
  raise 'only aggregate can publish' unless (job.dig('permissions', 'contents') == 'write') == (name == 'aggregate')
  job.fetch('steps').each do |step|
    next unless step['uses'].to_s.start_with?('actions/download-artifact@')
    artifact = step.fetch('with').fetch('name')
    raise "#{name} may only download explicit App artifacts" unless
      artifact.start_with?('index-') && (step['with'].keys - %w[name path]).empty?
  end
end

# The receiving job's run_attempt is not necessarily the producer's. Keep
# distinct outputs for the matrix cells and explicit names for every input.
%w[plan inspect interface-catalog].each do |producer|
  raise "missing #{producer} attempt" unless jobs[producer].dig('outputs', 'attempt') == '${{ github.run_attempt }}'
end
backends = %w[docker podman apptainer]
raise 'incorrect smoke matrix' unless
  jobs['smoke'].dig('strategy', 'matrix', 'include').map { |item| item.fetch('backend') } == backends
backend_step = jobs['smoke']['steps'].find { |s| s['id'] == 'backend_tasks' }
backends.each do |backend|
  raise "missing #{backend} producer attempt" unless
    jobs['smoke'].dig('outputs', backend) == "${{ steps.backend_tasks.outputs.#{backend} }}" &&
    backend_step['run'].include?('echo "${{ matrix.backend }}=$GITHUB_RUN_ATTEMPT" >> "$GITHUB_OUTPUT"')
end
plan_name = 'index-plan-${{ github.run_id }}-${{ needs.plan.outputs.attempt }}'
manifest_name = 'index-manifest-${{ github.run_id }}-${{ needs.inspect.outputs.attempt }}'
downloads = lambda do |job|
  jobs[job]['steps'].select { |s| s['uses'].to_s.start_with?('actions/download-artifact@') }
end
raise 'reader jobs must use their own producers' unless
  downloads.call('inspect').map { |s| s['with']['name'] } == [plan_name] &&
  downloads.call('smoke').map { |s| s['with']['name'] } == [manifest_name]
matrix = "needs.plan.outputs.route == 'matrix'"
empty = "needs.plan.outputs.route == 'empty'"
expected = [[plan_name, 'work', nil], [plan_name.sub('index-plan', 'index-empty'), 'work', empty],
            [manifest_name, 'work', matrix]]
backends.each do |backend|
  expected << ["index-smoke-#{backend}-${{ github.run_id }}-${{ needs.smoke.outputs.#{backend} }}", 'work/results', matrix]
end
expected << ['index-catalog-${{ github.run_id }}-${{ needs.interface-catalog.outputs.attempt }}',
             'work/catalog', "needs.interface-catalog.result == 'success' && needs.interface-catalog.outputs.digest != ''"]
raise 'aggregate must retrieve the exact producer attempts for the selected route' unless
  downloads.call('aggregate').map { |s| [s['with']['name'], s['with']['path'], s['if']] } == expected

plan = jobs.fetch('plan')
bundle_step = plan['steps'].find { |s| s['id'] == 'bundles' }
raise 'plan must carry observations bound to its digest' unless
  plan.dig('outputs', 'bundles') == '${{ steps.bundles.outputs.digest }}' &&
  plan['steps'].last.dig('with', 'path').lines.map(&:strip) == %w[work/plan.json work/bundles.json] &&
  bundle_step['run'].include?('--plan work/plan.json --output work/bundles.json')
preflight = plan['steps'].find_index { |s| s['run'].to_s.include?('scripts/check-index-bundle.py index --require-staged') }
raise 'check the previous publication before scanning' unless
  preflight && preflight < plan['steps'].find_index { |s| s['run'] == 'bash scripts/action-plan.sh' } &&
  !plan['steps'][preflight].key?('continue-on-error') && plan['steps'][preflight]['run'].include?('--preflight')
route = plan['steps'].find { |s| s['id'] == 'route' }
empty_steps = plan['steps'].select { |s| s['if'] == "steps.route.outputs.route == 'empty'" }
raise 'empty stages must be produced on the reader only for a validated empty plan' unless
  plan.dig('outputs', 'route') == '${{ steps.route.outputs.route }}' &&
  empty_steps.size == 2 && empty_steps[1]['uses'].start_with?('actions/upload-artifact@') &&
  empty_steps[1].dig('with', 'path') == 'work/empty' &&
  empty_steps[1].dig('with', 'name') == 'index-empty-${{ github.run_id }}-${{ github.run_attempt }}'
aggregate = jobs['aggregate']['steps']
producers = aggregate.first
raise 'verify upstream attempt numbers before downloading' unless
  producers['id'] == 'producers' && producers['env'] == {
    'ROUTE' => '${{ needs.plan.outputs.route }}',
    'PLAN' => '${{ needs.plan.outputs.attempt }}',
    'INSPECT' => '${{ needs.inspect.outputs.attempt }}',
    'DOCKER' => '${{ needs.smoke.outputs.docker }}',
    'PODMAN' => '${{ needs.smoke.outputs.podman }}',
    'APPTAINER' => '${{ needs.smoke.outputs.apptainer }}'
  }
snapshot, build, validate, commit = aggregate.last(4)
raise 'the same publication checks must guard both routes' unless
  [producers, snapshot, build, validate, commit].none? { |s| s.key?('if') || s.key?('continue-on-error') } &&
  snapshot['run'].include?('cp -R index/.') && build['run'].include?('index-phase.lisp aggregate') &&
  validate['run'].include?('scripts/check-index-bundle.py index --require-staged') && validate['run'].include?('--previous') &&
  !validate['run'].include?('--preflight') &&
  commit['run'].include?('if [[ "$remote_head" != "$GITHUB_SHA" ]]') && commit['run'].include?('git push origin HEAD:main')

notify = jobs.fetch('notify-hub')
app, dispatch, warning = notify.fetch('steps')
raise 'dispatch must be isolated from the writer and optional' unless
  commit['id'] == 'publish' && jobs['aggregate'].dig('outputs', 'published_commit') == '${{ steps.publish.outputs.commit }}' &&
  notify['permissions'] == {} && notify['continue-on-error'] && warning['if'] == 'failure()' &&
  app['uses'].start_with?('actions/create-github-app-token@') && app['id'] == 'app' &&
  app['with'] == { 'client-id' => '${{ vars.HUB_REFRESH_APP_CLIENT_ID }}',
                   'private-key' => '${{ secrets.HUB_REFRESH_APP_PRIVATE_KEY }}',
                   'owner' => 'taffish', 'repositories' => 'taffish.github.io', 'permission-actions' => 'write' } &&
  dispatch.dig('env', 'GH_TOKEN') == '${{ steps.app.outputs.token }}'

Dir.mktmpdir('index-routes') do |root|
  output = File.join(root, 'output')
  summary = File.join(root, 'summary')
  env = { 'GITHUB_OUTPUT' => output, 'GITHUB_STEP_SUMMARY' => summary, 'RUNNER_TEMP' => root }
  scripts = Shellwords.escape(File.expand_path('../scripts', __dir__))
  run = lambda do |script, ok = true|
    log, status = Open3.capture2e(env, 'bash', '-e', '-o', 'pipefail', '-c',
                                script.gsub('scripts/', "#{scripts}/"), chdir: root)
    raise "workflow step #{script} unexpected exit #{status}: #{log}" unless status.success? == ok
  end
  # Exercise the real publisher and dispatch scripts without a checkout or network.
  git_stub = <<~'BASH'
    git() {
      case "$1" in
        config|add|commit) return 0 ;;
        diff) [[ "$SCENARIO" == unchanged ]] ;;
        ls-remote) printf '%s\trefs/heads/main\n' "$REMOTE" ;;
        push) [[ "$SCENARIO" != rejected ]] ;;
        rev-parse) echo "$NEW_HEAD" ;;
        *) return 99 ;;
      esac
    }
  BASH
  env['GITHUB_SHA'] = 'a' * 40
  env['NEW_HEAD'] = 'b' * 40
  %w[unchanged moved rejected published].each do |scenario|
    env['SCENARIO'] = scenario
    env['REMOTE'] = scenario == 'moved' ? 'c' * 40 : env['GITHUB_SHA']
    File.write(output, '')
    run.call(git_stub + commit['run'], %w[unchanged published].include?(scenario))
    expected = scenario == 'published' ? "commit=#{env['NEW_HEAD']}\n" : ''
    raise "wrong notification after #{scenario}" unless File.read(output) == expected
  end
  env['INDEX_COMMIT'] = env['NEW_HEAD']
  File.write(summary, '')
  run.call("gh() { echo \"$*\" > request; }\n" + dispatch['run'])
  raise 'wrong Hub request' unless File.read(File.join(root, 'request')).strip ==
    'api --method POST repos/taffish/taffish.github.io/actions/workflows/hub-pages.yml/dispatches ' \
    '--silent -f ref=main -F inputs[check_only]=false -F inputs[index_refresh]=true'
  raise 'missing published commit' unless File.read(summary).include?(env['NEW_HEAD'])
  File.write(summary, '')
  run.call("gh() { return 1; }\n" + dispatch['run'], false)
  run.call(warning['run'])
  raise 'missing hourly fallback' unless File.read(summary).include?('hourly') && !File.read(summary).include?('Requested')
  puts 'OK: Hub refresh after publication only, non-blocking dispatch and hourly fallback'

  work = File.join(root, 'work')
  FileUtils.mkdir(work)
  counts = { docker: 0, podman: 1, apptainer: 2 }
  File.write(File.join(work, 'manifest.json'), JSON.generate({ counts: { tasks_by_backend: counts } }))
  backends.each_with_index do |backend, index|
    env['GITHUB_RUN_ATTEMPT'] = (index + 1).to_s
    File.write(output, '')
    run.call(backend_step['run'].gsub('${{ matrix.backend }}', backend))
    raise 'each matrix cell must report only its own attempt' unless
      File.read(output) == "count=#{index}\n#{backend}=#{index + 1}\n"
  end
  run.call(backend_step['run'].gsub('${{ matrix.backend }}', 'missing'), false)
  [
    ['matrix', '1', '1', '1', '2', '3', true],  # partial backend reruns
    ['matrix', '3', '3', '3', '3', '3', true],  # complete rerun
    ['empty', '1', '', '', '', '', true],        # aggregate alone
    ['matrix', '1', '1', '', '2', '3', false],
    ['matrix', '1', '1', '1', '4', '3', false],
    ['matrix', '1', '2', '1', '2', '3', false],
    ['matrix', '2', '1', '2', '2', '3', false],
    ['empty', '', '', '', '', '', false]
  ].each do |*attempts, ok|
    env.merge!(%w[ROUTE PLAN INSPECT DOCKER PODMAN APPTAINER].zip(attempts).to_h)
    run.call(producers['run'], ok)
  end
  raise 'missing retry instructions' unless File.read(summary).include?('one-day retention')
  planfile = File.join(work, 'plan.json')
  [[[], 'empty'], [[{}], 'matrix'], [nil, nil], [{}, nil]].each do |tasks, choice|
    File.write(planfile, JSON.generate({ tasks: tasks }))
    File.write(output, '')
    run.call(route['run'], !choice.nil?)
    raise "wrong route: #{tasks}" unless File.read(output) == (choice ? "route=#{choice}\n" : '')
    run.call(empty_steps[0]['run'], false) unless choice == 'empty'
  end
  puts 'OK: schedule/interval/delay, manual bypass, isolated catalog observer, App routes and producer attempts'

  # The observer job has no Lisp runtime. Run the real, offline zero-task
  # pipeline only from the plan job or a maintainer's SBCL checkout.
  if ARGV == ['--empty-plan']
    run.call('sbcl --script scripts/index-phase.lisp plan --no-org --index-dir index --output work/plan.json')
    run.call(route['run'])
    raise 'an empty plan unexpectedly required engines' unless File.read(output) == "route=empty\n"
    run.call(empty_steps[0]['run'])
    FileUtils.cp_r(File.join(work, 'empty', '.'), work)
    backends.each do |backend|
      doc = JSON.parse(File.read(File.join(work, 'results', "#{backend}.json")))
      raise "invalid empty #{backend} result" unless
        doc['backend'] == backend && doc['results'] == [] && doc['workers_used'] == 0 && doc['runtime_version'] == 'not-run'
    end
    File.write(output, '')
    run.call(bundle_step['run'])
    env['BUNDLES'] = File.read(output).strip.split('=').last
    env['OBSERVER'] = 'skipped'
    env['CATALOG'] = ''
    run.call(snapshot['run'])
    env['BUNDLES'] = '0' * 64
    run.call(build['run'], false)
    raise 'corrupt observation promoted' if File.exist?(File.join(root, 'index', 'index.json'))
    env['BUNDLES'] = File.read(output).strip.split('=').last
    # Simulate an authenticated producer receipt without network access.
    pin = 'b' * 40
    catalog = JSON.generate(schema_version: 2, profile: 'help-v1', entries: [])
    observation = {
      policy: 'taffish.index/interface-v1', base: nil, manifest: catalog,
      source: { repository: 'https://github.com/taffish/interface-catalog',
                ref: 'refs/tags/v1', commit: pin, committed_at: '2026-12-20T08:30:00Z',
                version: 'v1', schema_version: 2,
                profile: 'help-v1', manifest: { path: 'catalog.json', bytes: catalog.bytesize,
                                               sha256: Digest::SHA256.hexdigest(catalog) } }
    }
    FileUtils.mkdir(File.join(work, 'catalog'))
    artifact = File.join(work, 'catalog', 'interface-catalog-observation.json')
    File.write(artifact, JSON.generate(observation))
    env['OBSERVER'] = 'success'
    env['CATALOG'] = '0' * 64
    run.call(build['run'], false)
    raise 'corrupt catalog promoted' if File.exist?(File.join(root, 'index', 'index.json'))
    env['CATALOG'] = Digest::SHA256.file(artifact).hexdigest
    run.call(build['run'])
    run.call(validate['run'])
    published = JSON.parse(File.read(File.join(root, 'index', 'index.json')))
    raise 'catalog did not advance on the empty route' unless published.dig('interface_source', 'commit') == pin
    gate_path = File.join(root, 'index', 'gate-state.json')
    gate = JSON.parse(File.read(gate_path))
    File.write(gate_path, JSON.generate(gate.merge('results' => 'broken-cache')))
    run.call(plan['steps'][preflight]['run'])
    run.call(validate['run'], false)
    run.call(snapshot['run'])
    File.write(gate_path, JSON.generate(gate.merge('observations' => 'broken-ledger')))
    run.call(plan['steps'][preflight]['run'], false)
    File.write(gate_path, JSON.generate(gate))
    run.call(validate['run'])
    File.write(File.join(root, 'index-before', 'index.json'), '{}')
    run.call(validate['run'], false)
    File.write(File.join(work, 'results', 'docker.json'), '{}')
    run.call(build['run'], false)
    puts 'OK: empty plan, inspect, three no-engine results, pinned catalog, bundle comparison and corrupt-input rejection'
  end
end
