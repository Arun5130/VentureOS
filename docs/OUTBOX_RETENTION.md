# Scheduled outbox retention

Succeeded jobs expire 30 days after completion. Dead jobs expire 90 days after dead-lettering. The command removes expired jobs and keeps each event and its deduplication markers until the last job expires. It skips undispatched events and locked rows, and preserves pending and running jobs. Each batch commits independently.

## Set up the maintenance job

1. Connect to the target PostgreSQL cluster as a database administrator. Create these roles, then use the interactive password prompt for the maintenance login.

   ```sql
   CREATE ROLE outbox_maintenance LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
   CREATE ROLE outbox_retention_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
   \password outbox_maintenance
   ```

   Grant the login CONNECT on the project database if the cluster restricts CONNECT. Leave the function owner without a login or application-role memberships.

2. Set `DATABASE_URL` to the deployment's migration DSN and apply Alembic through `0001_retention`. Use the same migration credential used for the previous revisions. It must be able to assign the function owner and grant execution to the maintenance login.

   ```sh
   alembic -c apps/api/alembic.ini upgrade head
   ```

3. As the OS account that will run cleanup, create a private configuration directory and a `chmod 600` environment file at `$HOME/.config/ventureos/retention.env`. Set `VENTUREOS_MAINTENANCE_DSN` to the project database using the `outbox_maintenance` credential. If the deployment uses a PostgreSQL password file or secret manager, use its existing credential-delivery mechanism. A password-file configuration looks like this, with the host, database, and absolute file path replaced.

   ```sh
   export VENTUREOS_MAINTENANCE_DSN='host=DB_HOST dbname=DB_NAME user=outbox_maintenance passfile=/absolute/private/pgpass'
   ```

   Set the password file to `chmod 600` too. Use the same TLS settings as the project's other database credentials.

4. Load the configuration and run the permission check using the Python environment where the API package is installed. This checks the login and function grant without pruning.

   ```sh
   . "$HOME/.config/ventureos/retention.env"
   /absolute/path/to/venv/bin/python -m ventureos.platform.retention --check
   ```

5. Schedule the same command without `--check`. For a host using cron, add a line like this via `crontab -e`. The example runs at 03:30 in the scheduler's timezone. Replace the Python path and route the output to your maintenance logs.

   ```cron
   30 3 * * * . "$HOME/.config/ventureos/retention.env" && /absolute/path/to/venv/bin/python -m ventureos.platform.retention >> "$HOME/.config/ventureos/retention.log" 2>&1
   ```

   If writing directly to a file, include it in the host's log rotation. After the first scheduled run, check for the JSON `outbox.retention` record and its event, job, and marker counts. The defaults inspect up to 100 candidate events per transaction and run up to 20 transactions. Use `--batch-size` and `--max-batches` to tune the run size.
