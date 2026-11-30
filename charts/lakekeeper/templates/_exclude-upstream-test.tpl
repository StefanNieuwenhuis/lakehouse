{{- /*
Excludes the upstream helm-test Pod (spike #3, finding C5, issue #10).

lakekeeper/lakekeeper 0.15.0 hard-codes templates/tests/bootstrap.yaml, a
`helm.sh/hook: test` Pod with the unpinned image curlimages/curl:latest and no
resources. The image is a literal, not a value, and the template has no
condition, so values can't pin or disable it.

Helm parses every template file of a chart and its subcharts into one template
set, each file named by its path, and parses parent-chart files after subchart
files (deepest path first). The define below therefore replaces the upstream
file's template with an empty one, so `helm template` and `helm install` render
nothing for it, and `helm test lakekeeper` runs no upstream Pod. The upstream
test only calls the bootstrap API, which is #11's job anyway.

The body must not be empty: Go's text/template keeps an existing template when
a later define of the same name has an empty body, so it renders "" instead.

The name is "<this chart>/charts/<subchart>/templates/tests/bootstrap.yaml".
If a chart bump renames or moves that file, the Pod comes back and
`make lint-charts` fails on it (kube-linter: no requests or limits).
*/ -}}
{{- define "lakekeeper/charts/lakekeeper/templates/tests/bootstrap.yaml" -}}
{{- "" -}}
{{- end -}}
