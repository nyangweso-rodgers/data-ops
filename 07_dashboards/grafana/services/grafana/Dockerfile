# 07_dashboards/grafana/services/grafana/Dockerfile
# Grafana image, nothing added yet. Settings are in docker-compose-grafana.base.yml, data sources
# and dashboards in config/grafana/ (mounted, so a change needs no rebuild).
# Extra data source plugins go here: RUN grafana cli --pluginsDir <dir> plugins install <id>
# 13.0 follows the latest 13.0.x patch. Releases: https://github.com/grafana/grafana/releases
FROM grafana/grafana:13.0
