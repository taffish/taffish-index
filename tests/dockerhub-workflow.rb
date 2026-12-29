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
raise unless mirror["permissions"] == { "contents" => "read" }
raise unless mirror.dig("concurrency", "cancel-in-progress") == false
preview, writer = mirror["jobs"].values_at("preview", "reconcile")
raise if preview.key?("environment") || preview.to_s.match?(/secrets[.\[]|--apply/)
raise unless writer["environment"] == "dockerhub"
["taffish/taffish-index", "refs/heads/main", "vars.DOCKERHUB_ENABLED == 'true'",
 "vars.DOCKERHUB_AUTO == 'true'", "workflow_run.conclusion == 'success'",
 "head_repository.full_name == github.repository"].each { |gate| raise gate unless writer["if"].include?(gate) }

[preview, writer].each do |job|
  steps = job["steps"]
  raise unless steps.first["with"] == { "ref" => "refs/heads/main", "persist-credentials" => false }
  raise if steps.to_s.match?(/download-artifact|git push|docker login/)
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
guard = steps[checks]["run"].split("export INDEX_COMMIT").first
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
edits = steps.select { |step| step["run"].to_s.include?("--apply") }
raise unless edits.size == 3
preview_step = preview["steps"].find { |s| s["run"].to_s.include?("--report preview.json") }
([preview_step] + edits).each do |step|
  raise "missing phase summary" unless step.fetch("run").include?('--summary "$GITHUB_STEP_SUMMARY"')
end
management = "secrets[inputs.pilot && 'DOCKERHUB_TOKEN' || 'DOCKERHUB_ADMIN_TOKEN']"
edits.zip(%w[prepare sync describe], %w[ADMIN_TOKEN TOKEN DESCRIPTION_TOKEN]).each do |step, mode, key|
  raise unless steps.index(step) > checks && step["run"].include?("dockerhub.py #{mode} --apply")
  raise unless step["run"].include?('--scope "$SCOPE" --limit "$LIMIT"')
  source = mode == "sync" ? "secrets.DOCKERHUB_TOKEN" : management
  raise "unexpected secret for #{mode}" unless step["env"]["DOCKERHUB_#{key}"] == '${{ ' + source + ' }}'
end
describe = edits.last
raise unless describe["if"].include?("inputs.mode == 'describe'") &&
  describe["if"].include?("github.event_name != 'workflow_dispatch' && vars.DOCKERHUB_AUTO_DESCRIBE == 'true'")
raise if describe["run"].match?(/--promote|dockerhub\.py (sync|prepare)/)
raise unless writer.to_s.scan(/secrets[.\[]/).size == 3
puts "Docker Hub workflow: triggers, read-only preview, verification, scoped writes and shell syntax OK"
