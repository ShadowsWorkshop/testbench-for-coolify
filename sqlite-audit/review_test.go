package database_test

import (
	"fmt"
	"go/ast"
	"go/constant"
	"go/token"
	"go/types"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"app/internal/backupstorage"
	"app/internal/database"
	"app/internal/runtimestore"
	"app/internal/stopping"
	"github.com/redis/go-redis/v9"
)

// Expand a few reviewed runtime choices. Preserve the SQL exactly as it
// occurs in the AST, including joined constants and the SBOM correlation.
func expand(p *source, e ast.Expr, values map[string]string) (string, bool) {
	if v := p.Types[e].Value; v != nil && v.Kind() == constant.String {
		return constant.StringVal(v), true
	}
	if v, ok := values[types.ExprString(e)]; ok {
		return v, true
	}
	if sum, ok := e.(*ast.BinaryExpr); ok && sum.Op == token.ADD {
		x, a := expand(p, sum.X, values)
		y, b := expand(p, sum.Y, values)
		return x + y, a && b
	}
	if call, ok := e.(*ast.CallExpr); ok && len(call.Args) == 2 && types.ExprString(call.Fun) == "fmt.Sprintf" {
		format, a := expand(p, call.Args[0], values)
		arg, b := expand(p, call.Args[1], values)
		if a && b {
			return fmt.Sprintf(format, arg), true
		}
	}
	if call, ok := e.(*ast.CallExpr); ok && len(call.Args) == 1 {
		if sel, ok := call.Fun.(*ast.SelectorExpr); ok && sel.Sel.Name == "Replace" {
			if repl, ok := sel.X.(*ast.CallExpr); ok && types.ExprString(repl.Fun) == "strings.NewReplacer" && len(repl.Args)%2 == 0 {
				var pairs []string
				for _, arg := range repl.Args {
					v, ok := expand(p, arg, values)
					if !ok {
						return "", false
					}
					pairs = append(pairs, v)
				}
				v, ok := expand(p, call.Args[0], values)
				return strings.NewReplacer(pairs...).Replace(v), ok
			}
		}
	}
	return "", false
}

func review(a *database.Audit, p *source, call *ast.CallExpr, at string) {
	add := func(q string) {
		a.Variants[q] = append(a.Variants[q], at)
	}
	direct := func(values map[string]string) {
		for _, arg := range call.Args {
			if q, ok := expand(p, arg, values); ok && startsSQL(q) {
				add(q)
				return
			}
		}
	}
	file, _, _ := strings.Cut(at, ":")
	switch file {
	case "handlers/webhooks/repository.go":
		// models.List[Application] uses models.query with soft deletes.
		for _, where := range []string{"git_branch=$1 AND ", "git_branch=ANY($1) AND ", ""} {
			number := "2"
			if where == "" {
				number = "1"
			}
			if q, ok := expand(p, call.Args[2], map[string]string{"where": where, "apiwrite.String(int64(len(args)))": number}); ok {
				add("SELECT * FROM applications WHERE (" + q + ") AND applications.deleted_at IS NULL ORDER BY id")
			}
		}
	case "handlers/web/sbom/download.go":
		direct(nil)
	case "handlers/api/variables/list.go":
		for _, kind := range []string{"team", "server", "project", "environment"} {
			direct(map[string]string{"kind": kind})
		}
	case "handlers/api/servers/settings.go", "internal/export/children.go":
		// Read the actual alternatives for the server fields or the backup owners.
		for _, f := range p.files {
			if !(f.Pos() <= call.Pos() && call.End() <= f.End()) {
				continue
			}
			last := ""
			ast.Inspect(f, func(n ast.Node) bool {
				stmt, ok := n.(*ast.AssignStmt)
				if !ok || len(stmt.Lhs) != 1 || len(stmt.Rhs) != 1 || stmt.Pos() >= call.Pos() {
					return true
				}
				name := types.ExprString(stmt.Lhs[0])
				if name == "fields" || name == "owners" {
					if value, ok := expand(p, stmt.Rhs[0], nil); ok {
						if stmt.Tok == token.ADD_ASSIGN {
							value = last + value
						}
						direct(map[string]string{name: value})
						last = value
					}
				}
				return true
			})
		}
	case "internal/apiview/database_fields.go":
		direct(nil)
	case "internal/jobs/misc/delete_resource.go", "internal/jobs/backups/database_source.go", "internal/stopping/resource.go":
		for model, table := range stopping.Tables {
			server, own := "NULL::bigint", "NULL::bigint"
			if model == "Service" {
				server, own = "server_id", "r.server_id"
			}
			direct(map[string]string{"table": table, "r.Table": table, "server": server, "own": own})
		}
	case "internal/jobs/servers/manager.go":
		direct(map[string]string{"paid": "", "strconv.Itoa(serverBatch)": "500"})
	case "internal/jobs/misc/delete_backups.go", "internal/jobs/backups/moving.go", "internal/backupschedules/destinations.go",
		"handlers/web/backups/volume_executions.go", "handlers/web/dashboard/backups.go", "handlers/web/s3storages/backups.go":
		if file == "internal/jobs/backups/moving.go" {
			// runningDatabaseBackups reads a database name. Restart updates executions.
			for model, table := range stopping.Tables {
				if strings.HasPrefix(model, "Standalone") {
					direct(map[string]string{"table": table})
				}
			}
			direct(map[string]string{"table": "service_databases"})
			for _, table := range []string{"scheduled_database_backup_executions", "scheduled_volume_backup_executions", "scheduled_task_executions"} {
				direct(map[string]string{"r.executions": table})
			}
			return
		}
		for _, k := range []backupstorage.Kind{backupstorage.Database, backupstorage.Volume} {
			table, name := k.Replicas, "''"
			if file == "handlers/web/dashboard/backups.go" {
				table = k.Executions
				if k.ScheduleKey == backupstorage.Database.ScheduleKey {
					name = "COALESCE(database_name,'')"
				}
			}
			direct(map[string]string{
				"s.Executions": k.Executions, "s.ScheduleKey": k.ScheduleKey, "s.Replicas": k.Replicas, "s.Schedules": k.Schedules,
				"table": table, "foreign": k.ScheduleKey, "name": name, "r.executions": k.Executions,
				"d.Kind": strings.TrimSuffix(k.ScheduleKey, "_id"), "kind.pivot": k.Destinations, "kind.key": k.DestinationID,
			})
		}
	case "handlers/web/backups/volume.go":
		if strings.HasSuffix(types.ExprString(call.Fun), ".QueryRowContext") {
			for _, k := range []backupstorage.Kind{backupstorage.Database, backupstorage.Volume} {
				order := "id DESC"
				if k.ScheduleKey == backupstorage.Database.ScheduleKey {
					order = "created_at DESC"
				}
				direct(map[string]string{"executions": k.Executions, "key": k.ScheduleKey, "order": order})
			}
		}
	case "internal/backupstorage/local.go":
		if strings.HasSuffix(types.ExprString(call.Fun), ".ExecContext") {
			for _, k := range []backupstorage.Kind{backupstorage.Database, backupstorage.Volume} {
				direct(map[string]string{"k.Replicas": k.Replicas})
			}
		}
	case "internal/apiview/services.go":
		for _, table := range []string{"standalone_dockers", "swarm_dockers"} {
			direct(map[string]string{"table": table})
		}
	case "internal/jobs/backups/task.go":
		if strings.HasSuffix(types.ExprString(call.Fun), ".QueryContext") {
			for _, table := range []string{"service_applications", "service_databases"} {
				direct(map[string]string{"table": table})
			}
		}
	}
}

func startsSQL(value string) bool {
	head, _, _ := strings.Cut(strings.TrimSpace(value), " ")
	switch head {
	case "WITH", "SELECT", "DELETE", "UPDATE", "INSERT":
		return true
	}
	return false
}

// Use real go-redis argument encoding and the SQLite hook, with a temporary
// store. Run pipeline members alone too, since the first error stops a pipeline.
func checkRedis(t *testing.T) {
	ctx := t.Context()
	c, err := runtimestore.Open("sqlite:" + filepath.Join(t.TempDir(), "cache.sqlite"))
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	const key = "audit"
	record := func(cmd redis.Cmder) {
		fmt.Printf("STORE %v error=%v\n", cmd.Args(), cmd.Err())
	}
	p := c.Pipeline()
	p.StrLen(ctx, key)
	p.GetRange(ctx, key, 0, 255)
	_, err = p.Exec(ctx)
	fmt.Printf("STORE pipeline error=%v\n", err)
	record(c.StrLen(ctx, key))
	record(c.GetRange(ctx, key, 0, 255))
	record(c.HGetAll(ctx, key))
	record(c.SetNX(ctx, key, 1, 0))
	record(c.SetNX(ctx, key, 1, time.Hour))
	record(c.SetArgs(ctx, key, 2, redis.SetArgs{Mode: "XX", KeepTTL: true}))
	record(c.SetArgs(ctx, key+"2", 2, redis.SetArgs{Mode: "NX", TTL: time.Millisecond}))
	record(c.ZRange(ctx, key, 0, -1))
	record(c.Scan(ctx, 0, key+"*", 1000))
	record(c.Keys(ctx, key+"?*"))
	p = c.TxPipeline()
	p.SetNX(ctx, "timer", 1, time.Hour)
	p.SetNX(ctx, "bytes", 0, time.Hour)
	p.IncrBy(ctx, "bytes", 1)
	_, err = p.Exec(ctx)
	fmt.Printf("STORE upload pipeline error=%v\n", err)
}
