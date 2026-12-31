# 07_dashboards/grafana/services/grafana-init-db/Dockerfile
# Runs scripts/init_db.sh once, before Grafana starts. Only psql is used from this image, so its
# version doesn't have to match the server's.
FROM postgres:14.18
