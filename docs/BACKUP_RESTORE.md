# PostgreSQL backup and restore

## Nightly backup on the VPS

Install the PostgreSQL 17 client tools where the scheduled job runs. Configure a libpq service file and passfile for a backup account that can read the entire VentureOS database, including rows protected by forced RLS. Keep both files readable only by the backup operator. Keep the archive directory private and on storage that survives database-container loss.

Run this command with the deployment's libpq settings and private backup directory. The script creates a custom-format dump, checks that PostgreSQL can list its archive contents, and renames the completed file atomically. Errors leave the previous backups available.

```sh
PGSERVICE=ventureos-backup VENTUREOS_BACKUP_DIR=/srv/ventureos/backups sh ops/backup.sh
```

For a host whose cron daemon uses UTC, the following entry runs at 02:30 UTC. Substitute the deployment checkout and backup directory. The VPS scheduler, backup credentials, and destination need to be provisioned before claiming the 24-hour recovery point target.

```cron
30 2 * * * cd /srv/ventureos/app && PGSERVICE=ventureos-backup VENTUREOS_BACKUP_DIR=/srv/ventureos/backups /bin/sh ops/backup.sh
```

## Restore drill

1. Pause writes on the drill source or use a quiescent synthetic database so counts can be compared to the backed-up state.
2. Create a fresh PostgreSQL 17 instance with the required extensions available. Provision the documented application logins and the retention owner before restoring. Restore the original role ownership and grants. A disposable fixture can load `apps/api/tests/db/roles.sql` and apply the migrations in a separate bootstrap database to create the two procurement owner roles at cluster scope.
3. Restore the archive into a newly created, empty database with `pg_restore --exit-on-error --single-transaction --dbname=<empty database> <archive>`. Use a restore operator allowed to restore owners and grants.
4. Set `VENTUREOS_RESTORE_SOURCE_DSN`, `VENTUREOS_RESTORE_TARGET_DSN`, and `VENTUREOS_RESTORE_TENANT_DSN` through the environment. Point the last DSN at the restored database using its real `app_tenant` login. Run `python ops/verify_restore.py` from the checkout. The verifier compares business table counts, reconciles inventory and reservations, and checks tenant-visible and foreign rows for inventory and Intelligence.
5. Preserve the verification output with the drill record. Keep the restored database separate from the live application until it passes.

The application restore uses a database dump. Provision the global roles and credentials separately. Database backups contain sensitive application data, including credential hashes.

## December 7, 2026 local drill

The backup script produced a custom-format archive from the quiescent benchmark database after the load run. A fresh PostgreSQL 17 container restored it with the application grants intact. Source and restored counts matched across all 24 checked tables, including 100 tenants, 5,000 catalog products, 200,884 stock movements, two forecasts, and two reorder recommendations. Inventory balances reconciled with the ledger. The real `app_tenant` login read its own forecast and reorder rows and could not read the other buyer's rows.
