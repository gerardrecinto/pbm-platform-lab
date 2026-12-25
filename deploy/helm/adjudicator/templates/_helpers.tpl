{{- define "adj.podTemplate" -}}
metadata:
  labels:
    app: {{ .Release.Name }}
    release-label: {{ .Values.release | quote }}
    service.istio.io/canonical-revision: {{ .Values.release | quote }}   # Istio puts this on every Envoy metric
  annotations:
    prometheus.io/scrape: "true"
    prometheus.io/port: "8080"
    prometheus.io/path: /metrics
spec:
  serviceAccountName: {{ .Release.Name }}
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    seccompProfile: {type: RuntimeDefault}
  containers:
    - name: adjudicator
      image: "{{ .Values.image.repository }}:{{ .Values.image.tag }}"
      imagePullPolicy: {{ .Values.image.pullPolicy }}
      env:
        - {name: LOG_FORMAT, value: {{ .Values.logFormat | quote }}}
        - {name: RELEASE, value: {{ .Values.release | quote }}}
        - {name: FAULT_PCT, value: {{ .Values.faultPct | quote }}}
        - {name: DRAIN_SECONDS, value: {{ .Values.drainSeconds | quote }}}
        {{- if .Values.redis.enabled }}
        - {name: REDIS_ADDR, value: "{{ .Release.Name }}-redis:6379"}
        {{- end }}
        {{- if .Values.hec.enabled }}
        - {name: HEC_URL, value: {{ default (printf "http://%s-collector:8088" .Release.Name) .Values.hec.url | quote }}}
        - {name: HEC_TOKEN, value: {{ .Values.hec.token | quote }}}
        {{- end }}
        - name: API_TOKEN
          valueFrom:
            secretKeyRef: {name: {{ .Release.Name }}-token, key: token, optional: true}
      ports: [{name: http, containerPort: 8080}]
      readinessProbe: {httpGet: {path: /healthz, port: http}}
      livenessProbe: {httpGet: {path: /healthz, port: http}, initialDelaySeconds: 5}
      resources: {{- toYaml .Values.resources | nindent 8 }}
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities: {drop: [ALL]}
{{- end }}
