# Offline workflow contract: the observer may report to the maintainer, never
# feed a candidate URL to the App publisher. Ruby's YAML parser is stdlib.
require 'yaml'

jobs = YAML.safe_load(File.read(File.join(__dir__, '../.github/workflows/build-index.yml'))).fetch('jobs')
observer = jobs.fetch('interface-catalog')
raise 'observer must run independently on the daily schedule' unless
  observer.fetch('if') == "github.event_name == 'schedule'" && !observer.key?('needs')
raise 'observer must not have credentials for writing' unless
  observer.fetch('permissions') == { 'contents' => 'read' } && !observer.key?('env')
steps = observer.fetch('steps')
checkout = steps.find { |s| s['uses'].to_s.start_with?('actions/checkout@') }
raise 'no persisted credentials' unless checkout.fetch('with').fetch('persist-credentials') == false
verify = steps.find { |s| s['id'] == 'verify' }
raise 'verification may not block the App workflow' unless verify.fetch('continue-on-error') == true
raise 'verifier must run in a private runner directory' unless
  verify.fetch('run').include?('scripts/check-interface-catalog.py --output "$RUNNER_TEMP/interface-catalog-observation.json"')
upload = steps.find { |s| s['uses'].to_s.start_with?('actions/upload-artifact@') }
raise 'upload only the checked URL, only on success' unless
  upload.fetch('if') == "steps.verify.outcome == 'success'" &&
  upload.fetch('with').fetch('path') == '$' + '{{ runner.temp }}/interface-catalog-observation.json' &&
  upload.fetch('with').fetch('retention-days').between?(1, 7)
raise 'failure should be visible' unless steps.any? { |s|
  s['if'] == "steps.verify.outcome == 'failure'" && s.fetch('run', '').include?('::warning::') &&
    s.fetch('run', '').include?('GITHUB_STEP_SUMMARY')
}
jobs.reject { |name, _| name == 'interface-catalog' }.each do |name, job|
  raise "#{name} must not depend on the observer" if Array(job['needs']).include?('interface-catalog')
  job.fetch('steps').each do |step|
    next unless step['uses'].to_s.start_with?('actions/download-artifact@')
    artifact = step.fetch('with').fetch('name')
    raise "#{name} may only download explicit App artifacts" unless artifact.start_with?('index-')
  end
end
puts 'OK: independent, read-only, non-promoting catalog observation'
