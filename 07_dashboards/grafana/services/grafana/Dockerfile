# 07_dashboards/grafana/services/grafana/Dockerfile
# Grafana image plus the ClickHouse data source. Settings are in docker-compose-grafana.base.yml,
# data sources and dashboards in config/grafana/ (mounted, so a change needs no rebuild).
# 13.0 follows the latest 13.0.x patch. Releases: https://github.com/grafana/grafana/releases
FROM grafana/grafana:13.0

# Not in /var/lib/grafana/plugins: the grafana-data volume is mounted over it
ENV GF_PATHS_PLUGINS=/usr/share/grafana/plugins-installed
USER root
RUN mkdir -p "$GF_PATHS_PLUGINS" && chown grafana "$GF_PATHS_PLUGINS"
USER grafana

# More data sources: one line each
RUN grafana cli --pluginsDir "$GF_PATHS_PLUGINS" plugins install grafana-clickhouse-datasource 4.26.0
