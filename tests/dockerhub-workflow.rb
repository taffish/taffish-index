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
raise unless mirror["permissions"] == { "contents" => "read" }
raise unless mirror.dig("concurrency", "cancel-in-progress") == false
preview, writer = mirror["jobs"].values_at("preview", "reconcile")
raise if preview.key?("environment") || preview.to_s.match?(/secrets\.|--apply/)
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
edits = steps.select { |step| step["run"].to_s.include?("--apply") }
raise unless edits.size == 3
edits.zip(%w[prepare sync describe], %w[ADMIN_TOKEN TOKEN DESCRIPTION_TOKEN]).each do |step, mode, key|
  raise unless steps.index(step) > checks && step["run"].include?("dockerhub.py #{mode} --apply")
  raise unless step["run"].include?('--scope "$SCOPE" --limit "$LIMIT"')
  raise unless step.to_s.scan(/secrets\.([A-Z_]+)/).flatten == ["DOCKERHUB_#{key}"]
end
raise unless writer.to_s.scan(/secrets\./).size == 3
puts "Docker Hub workflow: triggers, read-only preview, verification, scoped writes and shell syntax OK"
