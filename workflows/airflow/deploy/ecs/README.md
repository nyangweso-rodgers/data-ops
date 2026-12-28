# Airflow on ECS (Fargate)

Templates for running this project on ECS. Nothing here is deployed yet: fill the
`<PLACEHOLDERS>`, then register the task definitions and create one service for each.

| File | Service | Size | Count |
|---|---|---|---|
| `task-definition.scheduler.json` | scheduler. With the LocalExecutor, tasks run inside it | 2 vCPU / 4 GB | exactly 1 |
| `task-definition.dag-processor.json` | parses the DAG files into the metadata database | 1 vCPU / 2 GB | 1 |
| `task-definition.apiserver.json` | UI, REST API and the execution API tasks report to, behind a load balancer on port 8080 | 1 vCPU / 2 GB | 1 or more |

The sizes match the limits in `docker-compose-airflow.prod.yml`, except the dag-processor:
compose gives it 1 GB, and Fargate's smallest size with 1 vCPU is 2 GB. Adjust them to the workload.

## How it maps to docker compose

A task definition is the ECS version of `docker-compose-airflow.base.yml` plus
`docker-compose-airflow.prod.yml`. It sets the same environment variable names, so
nothing in `include/` changes:

- `AIRFLOW_DB_HOST`, `AIRFLOW_DB_PORT`, `AIRFLOW_DB_USER`, `AIRFLOW_DB_PASSWORD`,
  `AIRFLOW_DB_NAME`, `AIRFLOW_DB_SCHEMA` and `AIRFLOW_DB_SSLMODE` point at RDS. The `airflow_metadata_db`
  connection (`include/configs/_shared/connections.yml`) reads them, so the watermarks
  sit in the same database as Airflow's own tables. `scripts/init.sh` reads them too.
- `AIRFLOW__DATABASE__SQL_ALCHEMY_CONN` is Airflow's own connection string to the same
  database: `postgresql+psycopg2://<user>:<password>@<host>:<port>/<db>?sslmode=require&options=-csearch_path%3Dairflow`.
  The `search_path` puts Airflow's tables in the `airflow` schema, which `scripts/init.sh` creates.
  Keep it in step with `AIRFLOW_DB_*`.
- Only the scheduler sets `AIRFLOW_INIT_DB=true`: it creates and migrates the metadata
  database. The api-server and the dag-processor wait for the migrations (`scripts/entrypoint.sh`).
- `AIRFLOW__CORE__EXECUTION_API_SERVER_URL` is how a running task reaches the api-server:
  in Airflow 3 tasks don't write to the metadata database, they report to the api-server's
  execution API. Set `<API_SERVER_URL>` (all three files) to an address the scheduler's tasks
  can reach on port 8080, such as an internal load balancer or a Service Connect name, for
  example `http://airflow-apiserver:8080`. Compose sets `http://airflow-apiserver:8080/execution/`.

There is no `RDS_*` step here. Compose maps `RDS_*` onto `AIRFLOW_DB_*`, but a task
definition sets `AIRFLOW_DB_*` directly.

## Before the first deploy

1. **Bake dags/ and config/ into the image.** The image contains only `include/` and
   `scripts/`; locally, compose bind-mounts `dags/`, `config/` and `plugins/`, and ECS has
   no bind mounts. Add these lines to the `Dockerfile`, next to the `include/` copy:

   ```dockerfile
   COPY --chown=airflow:root dags/ ./dags/
   COPY --chown=airflow:root config/ ./config/
   COPY --chown=airflow:root plugins/ ./plugins/
   ```

   Compose's mounts still override them in development.
2. **Push the image to ECR**, then set `<ACCOUNT_ID>`, `<REGION>`,
   `<AIRFLOW_REPOSITORY>` and `<IMAGE_TAG>` in all three files. Use an immutable tag
   (a commit SHA, not `latest`).
3. **RDS:** a Postgres instance the tasks' security group can reach on `<RDS_PORT>`, and
   a database user for Airflow. `init.sh` creates the database `<AIRFLOW_DB_NAME>` if it
   doesn't exist.
4. **One Secrets Manager secret** (`<SECRET_NAME>`): a JSON object with one key per
   name in the files' `secrets` blocks. The `valueFrom` suffix `:<KEY>::` picks one key.
   - `AIRFLOW__API_AUTH__JWT_SECRET` and `AIRFLOW__API__SECRET_KEY` must be the same values
     in all three services: the api-server signs the tokens that tasks and the UI present with them.
   - `AIRFLOW__CORE__FERNET_KEY` must never change after the first deploy: it encrypts
     values stored in the metadata database.
   - `PII_HASH_SALT` must be the same value the hashes were made with: changing it
     changes every hash.
5. **IAM roles:**
   - The execution role (`<AIRFLOW_EXECUTION_ROLE>`) pulls the image, reads the secret
     (`secretsmanager:GetSecretValue`, plus `kms:Decrypt` with a customer key), and
     writes CloudWatch logs (`logs:CreateLogGroup`, `logs:CreateLogStream`,
     `logs:PutLogEvents`).
   - The task role (`<AIRFLOW_TASK_ROLE>`) is what Airflow itself uses. `aws_default` is
     `aws://`, the default boto3 credential chain, so task logs reach S3 through this
     role: `s3:PutObject`, `s3:GetObject` and `s3:ListBucket` on `<LOG_BUCKET>/airflow/logs`.
6. **Task logs:** an S3 bucket (`<LOG_BUCKET>`), preferably with a lifecycle rule that
   expires old logs. Container output goes to CloudWatch, in the `/ecs/airflow` log group.
   - **Live logs need port 8793 from the api-server to the scheduler.** A task's log reaches
     S3 only when the task finishes. While it runs, the api-server fetches it from the
     scheduler's log server at `http://<scheduler task IP>:8793` - the scheduler records its
     IP on each task instance (`AIRFLOW__CORE__HOSTNAME_CALLABLE` = `get_host_ip_address` in
     its task definition), since a Fargate hostname may not resolve from the api-server.
     Allow inbound TCP 8793 on the scheduler's security group from the api-server's. Without it, a running task's Logs tab shows a connection error until the
     task finishes; finished tasks still read from S3.
7. **Admin user:** set `<ADMIN_USERNAME>` and `<ADMIN_EMAIL>`, and
   `APACHE_AIRFLOW_ADMIN_PASSWORD` in the secret. `init.sh` creates this user on the
   scheduler's first start.

## Which connections production gets

The scheduler's and the dag-processor's `secrets` lists hold only the variables of the production connections in
`connections.yml`:

- `sc_mysql_amtdb`
- `sc_postgres_sunculture_ep`
- `sc_postgres_reporting_service`
- `sc_clickhouse_cloud`
- `sc_jira_api`
- `sc_ccs_api`

The local test connections (`local_mysql_test`, `local_postgres`) are not set in
production, so the quotes test pipelines would fail there. Set `enabled: false` on their
tables, or keep them out of the production image, before deploying.

A connection added to `connections.yml` later needs its variables added here as well.
List every variable a connection uses with:

```bash
make connections   # in a running dev stack: shows each connection's variables
```

The dag-processor gets the same variables as the scheduler: it imports the same DAG files.
The api-server gets no connection variables: it runs no tasks and doesn't parse DAG files.

## Register and run

```bash
aws ecs register-task-definition --cli-input-json file://deploy/ecs/task-definition.scheduler.json
aws ecs register-task-definition --cli-input-json file://deploy/ecs/task-definition.dag-processor.json
aws ecs register-task-definition --cli-input-json file://deploy/ecs/task-definition.apiserver.json
```

Then create the three services:

- **Scheduler:** desired count 1. With `--deployment-configuration
  maximumPercent=100,minimumHealthyPercent=0`, a deploy stops the old scheduler before
  starting the new one, so two schedulers never run the LocalExecutor at once.
- **Dag-processor:** desired count 1.
- **Api-server:** behind an Application Load Balancer, with a target group on port 8080 and
  health check path `/api/v2/monitor/health`. The scheduler's security group must reach it on
  8080 too (`<API_SERVER_URL>`).

## Not covered yet

- **Infrastructure as code** (Terraform or CloudFormation) for the cluster, services,
  load balancer, roles and secret.
- **Scaling past one scheduler.** That needs the CeleryExecutor or a different executor,
  not more copies of this task.
