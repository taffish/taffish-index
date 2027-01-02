# Offline contract. Never dispatch a workflow or run its shell commands.
require 'yaml'
require 'open3'

def workflow(name)
  YAML.safe_load(File.read(File.join(__dir__, "../.github/workflows/#{name}.yml")))
end

mirror = workflow("dockerhub")
events = mirror.fetch("on") { mirror.fetch(true) }
raise unless events.keys.sort == %w[schedule workflow_dispatch workflow_run]
raise unless events.fetch("workflow_run") == {
  "workflows" => [workflow("build-index").fetch("name")],
  "branches" => ["main"], "types" => ["completed"]
}
raise unless events.dig("workflow_dispatch", "inputs", "mode", "default") == "plan"
raise unless events.dig("workflow_dispatch", "inputs", "pilot", "default") == false
raise unless events.dig("workflow_dispatch", "inputs", "mode", "options") ==
  %w[plan audit incremental daily full prepare sync promote describe migrate]
raise unless events["schedule"].map { |row| row["cron"] }.sort == ["41 3 * * 0", "41 3 * * 1-6"]
raise unless mirror["permissions"] == { "contents" => "read" }
raise unless mirror.dig("concurrency", "cancel-in-progress") == false
preview, partition, writer, collector = mirror["jobs"].values_at("preview", "partition", "reconcile", "collect")
[partition, collector].each { |job| raise if job.key?("environment") || job.to_s.match?(/secrets[.\[]|--apply/) }
raise unless writer["needs"] == "partition" && writer.dig("strategy", "fail-fast") == false
raise unless writer.dig("strategy", "max-parallel") == '${{ fromJSON(needs.partition.outputs.parallel) }}'
raise unless writer.dig("strategy", "matrix") == '${{ fromJSON(needs.partition.outputs.matrix) }}'
raise unless writer.dig("env", "SCOPE") == '${{ matrix.scope }}' && writer.dig("env", "LIMIT") == '${{ matrix.limit }}'
raise unless collector["needs"] == %w[partition reconcile]
raise unless collector["steps"][1]["with"] == { "pattern" => "dockerhub-part-*", "path" => "parts" }
raise unless collector.to_s.include?("dockerhub_matrix.py collect") && partition.to_s.include?("dockerhub_matrix.py plan")
raise unless writer.to_s.include?("dockerhub_readback.py --scope")
raise unless writer["if"] == "needs.partition.outputs.work == 'true'" && collector["steps"][1]["if"] == writer["if"]
raise unless partition["permissions"] == { "contents" => "read", "actions" => "read" }
history = partition["steps"].find { |s| s["run"].to_s.include?("dockerhub_history.py") }
raise unless history["env"] == { "GH_TOKEN" => '${{ github.token }}' } && history["if"].include?("workflow_run")
raise unless mirror.to_s.scan(/github\.token/).size == 1
raise if preview.key?("environment") || preview.to_s.match?(/secrets[.\[]|--apply/)
raise unless writer["environment"] == "dockerhub"
["taffish/taffish-index", "refs/heads/main", "vars.DOCKERHUB_ENABLED == 'true'",
 "vars.DOCKERHUB_AUTO == 'true'", "workflow_run.conclusion == 'success'",
 "head_repository.full_name == github.repository"].each { |gate| raise gate unless partition["if"].include?(gate) }

[preview, partition, writer, collector].each do |job|
  steps = job["steps"]
  ref = [preview, partition].include?(job) ? "refs/heads/main" : '${{ needs.partition.outputs.commit }}'
  raise unless steps.first["with"] == { "ref" => ref, "persist-credentials" => false }
  raise if steps.to_s.match?(/git push|docker login/)
  raise if job != collector && steps.to_s.include?("download-artifact")
  steps.each do |step|
    next unless step["run"]
    raise if step["run"].include?('${{')
    _, err, result = Open3.capture3("bash", "-n", stdin_data: step["run"])
    raise err unless result.success?
  end
end

steps = writer["steps"]
checks = steps.index { |step| step["id"] == "verify" }
raise unless steps[checks]["run"].include?("check-index-bundle.py index --require-staged")
guard = partition["steps"].last["run"].split("export INDEX_COMMIT").first
raise unless guard.include?("$PILOT")
def approved?(guard, mode, scope, allowed="one", event="workflow_dispatch", pilot="true")
  env = { "MODE" => mode, "PILOT" => pilot, "REQUESTED" => scope,
          "DOCKERHUB_SCOPE" => allowed, "GITHUB_EVENT_NAME" => event }
  Open3.capture3(env, "bash", "-e", stdin_data: guard).last.success?
end
%w[prepare sync describe].each { |mode| raise unless approved?(guard, mode, "one") }
raise if approved?(guard, "promote", "one") || approved?(guard, "prepare", "")
raise if approved?(guard, "prepare", "*", "*") || approved?(guard, "describe", "one,two", "one,two")
raise if approved?(guard, "sync", "two") || approved?(guard, "prepare", "one", "one", "schedule")
raise unless approved?(guard, "promote", "one,two", "*", "workflow_dispatch", "false")
%w[full incremental daily].each { |mode| raise if approved?(guard, mode, "one") }
selector = partition["steps"].last["run"].split('case "$MODE" in').last.split("python3 -B").first
def level(selector, mode, schedule="", enabled="true")
  env = { "MODE" => mode, "SCHEDULE" => schedule, "DOCKERHUB_AUTO_PREPARE" => "true",
          "DOCKERHUB_AUTO_DESCRIBE" => "true", "DOCKERHUB_FOLLOW_LATEST" => enabled }
  out, _, status = Open3.capture3(env, "bash", "-e", stdin_data:
    'case "$MODE" in' + selector + 'echo "$MODE $CHECK_LEVEL"')
  status.success? && out.strip
end
raise unless level(selector, "auto") == "auto incremental"
raise unless level(selector, "auto", "41 3 * * 0") == "auto full"
raise unless level(selector, "auto", "41 3 * * 1-6") == "auto daily"
raise if level(selector, "auto", "other")
%w[full incremental daily].each do |mode|
  raise unless level(selector, mode) == "auto " + mode
  raise if level(selector, mode, "", "false")
end
edits = steps.select { |step| step["run"].to_s.include?("--apply") }
raise unless edits.size == 3
preview_step = preview["steps"].find { |s| s["run"].to_s.include?("--report preview.json") }
([preview_step] + edits).each do |step|
  raise "missing phase summary" unless step.fetch("run").include?('--summary "$GITHUB_STEP_SUMMARY"')
end
management = "secrets[inputs.pilot && 'DOCKERHUB_TOKEN' || 'DOCKERHUB_ADMIN_TOKEN']"
raise unless mirror.to_s.scan(/vars\.DOCKERHUB_USERNAME/).size == edits.size
edits.zip(%w[prepare sync describe], %w[ADMIN_TOKEN TOKEN DESCRIPTION_TOKEN]).each do |step, mode, key|
  raise unless step.dig("env", "DOCKERHUB_USERNAME") == '${{ vars.DOCKERHUB_USERNAME }}'
  raise unless steps.index(step) > checks && step["run"].include?("dockerhub.py #{mode} --apply")
  raise unless step["if"].include?("contains(fromJSON(needs.partition.outputs.plan).phases, '#{mode}')")
  raise unless step["run"].include?('--scope "$SCOPE" --limit "$LIMIT"')
  source = mode == "sync" ? "secrets.DOCKERHUB_TOKEN" : management
  raise "unexpected secret for #{mode}" unless step["env"]["DOCKERHUB_#{key}"] == '${{ ' + source + ' }}'
end
describe = edits.last
raise unless edits.first(2).all? { |step| step["if"].include?("matrix.describe_only != true") }
raise unless describe.dig("env", "STANDALONE").include?("|| matrix.describe_only == true")
raise unless describe.dig("env", "STANDALONE").include?("inputs.mode == 'describe'")
raise if describe["run"].match?(/--promote|dockerhub\.py (sync|prepare)/)
raise unless edits[1]["run"].include?("--after mirror-prepare.json") && edits[2]["run"].include?("--after mirror-sync.json")
raise unless writer.to_s.scan(/secrets[.\[]/).size == 3
puts "Docker Hub workflow: triggers, read-only preview, verification, scoped writes and shell syntax OK"
