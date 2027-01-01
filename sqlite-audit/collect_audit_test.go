package database_test

import (
	"fmt"
	"go/ast"
	"go/format"
	"go/types"
	"io/fs"
	"maps"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"app/database/migrations"
	"app/internal/database"
	"app/internal/schema"
)

// CreateSQLite imports database. Use the external test package for this part
// and for Coolify's internal/sqlcheck collector, which imports apiwrite.
func TestSQLiteAudit(t *testing.T) {
	address := "sqlite:" + filepath.Join(t.TempDir(), "audit.sqlite")
	db, err := database.Open(address, database.Options{})
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if err := schema.CreateSQLite(t.Context(), address, db, migrations.Services{Log: t.Logf}); err != nil {
		t.Fatal(err)
	}
	ran, err := schema.Batches(t.Context(), db)
	if err != nil {
		t.Fatal(err)
	}
	for _, m := range migrations.All {
		if ran[m.Name] == 0 {
			t.Fatalf("missing migration %s", m.Name)
		}
	}
	root, err := filepath.Abs("../..")
	if err != nil {
		t.Fatal(err)
	}
	c, err := collect(root)
	if err != nil {
		t.Fatal(err)
	}
	a := database.Audit{Root: root, Files: c.files, Queries: map[string][]string{}, Literal: map[string][]string{}, Dynamic: map[string]string{}}
	a.History, a.Variants = map[string][]string{}, map[string][]string{}
	for _, s := range c.found {
		a.Add(a.Site(s.at), s.text, false)
	}
	files := map[string]bool{}
	redis := map[string][]string{}
	for _, p := range c.packages {
		for _, f := range p.files {
			files[c.files.Position(f.Pos()).Filename] = true
			a.Walk(f, p.Info)
		}
		p.calls(func(call *ast.CallExpr) {
			at := a.Site(c.files.Position(call.Pos()))
			for _, s := range c.sinksOf(p, call) {
				if _, ok := p.resolve(call, s); !ok {
					var args []string
					for _, arg := range call.Args {
						if tp := p.TypeOf(arg); tp != nil && types.Identical(tp, types.Typ[types.String]) {
							args = append(args, types.ExprString(arg))
						}
					}
					a.Dynamic[at] = fmt.Sprintf("%s %q", types.ExprString(call.Fun), args)
					review(&a, p, call, at)
				}
			}
			_, id := p.callee(call)
			fn, ok := p.Uses[id].(*types.Func)
			if !ok || fn.Pkg() == nil {
				return
			}
			path := fn.Pkg().Path()
			if path != "github.com/redis/go-redis/v9" && !(path == "app/internal/runtimestore" && fn.Name() == "NewScript") {
				return
			}
			name := fn.Name()
			if path == "app/internal/runtimestore" {
				name = "runtimestore.NewScript"
			}
			redis[name] = append(redis[name], at)
			switch name {
			case "Do", "Scan", "Keys", "SetArgs", "ZRange", "ZRangeWithScores", "Eval", "EvalSha", "Run", "SetNX", "SetXX", "GetRange", "StrLen", "HGetAll", "Expire", "Set":
				var b strings.Builder
				if err := format.Node(&b, c.files, call); err != nil {
					t.Fatal(err)
				}
				fmt.Printf("OPTIONS %s %q\n", at, b.String())
			}
		})
	}
	// Fail on a new build constraint or nested module instead of silently
	// claiming all source files were checked.
	err = filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if !entry.IsDir() && strings.HasSuffix(path, ".go") && !strings.HasSuffix(path, "_test.go") && !files[path] {
			t.Errorf("missing source file %s", path)
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range slices.Sorted(maps.Keys(redis)) {
		slices.Sort(redis[name])
		fmt.Printf("REDIS %s %s\n", name, strings.Join(redis[name], ","))
	}
	fmt.Printf("AUDIT migrations=%d files=%d dynamic_sites=%d\n", len(migrations.All), len(files), len(a.Dynamic))
	routes(&a, c)
	a.Check(t, db)
	checkRedis(t)
}
