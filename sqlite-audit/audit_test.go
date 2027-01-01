package database

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"errors"
	"fmt"
	"go/ast"
	"go/constant"
	gotoken "go/token"
	"go/types"
	"io"
	"maps"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
)

// Only code in this package can reach translate and the underlying driver.
type Audit struct {
	Root     string
	Files    *gotoken.FileSet
	Queries  map[string][]string
	History  map[string][]string
	Variants map[string][]string
	Literal  map[string][]string
	Dynamic  map[string]string
}

func (a *Audit) Site(pos gotoken.Position) string {
	path, err := filepath.Rel(a.Root, pos.Filename)
	if err != nil {
		panic(err)
	}
	return fmt.Sprintf("%s:%d", path, pos.Line)
}

// The runtime store uses another SQLite database. Baseline generation and
// PostgreSQL advisory locks in schema.go run on PostgreSQL only.
func (a *Audit) Add(at, query string, literal bool) {
	query = strings.TrimSpace(query)
	if strings.HasPrefix(at, "internal/runtimestore/") || strings.HasPrefix(at, "internal/schema/baseline/") ||
		strings.HasPrefix(at, "internal/schema/schema.go:") && strings.Contains(query, "pg_") ||
		query == "SHOW server_version" || query == "" {
		return
	}
	group := a.Queries
	if strings.HasPrefix(at, "database/migrations/") {
		// The schema builder also has variadic methods that take a table
		// or column name rather than a SQL string.
		if !auditStart.MatchString(query) {
			return
		}
		group = a.History
	} else if literal {
		group = a.Literal
	}
	group[query] = append(group[query], at)
}

var auditStart = regexp.MustCompile("(?is)^\\s*\\(*\\s*(select\\s+.+|insert\\s+into\\s+|update\\s+\\S+\\s+set\\s+|delete\\s+from\\s+|with\\s+.+?\\bas\\s*\\(|(create|drop|alter)\\s+(unique\\s+)?(table|index|view|trigger)\\s+|pragma\\s+|values\\s*\\()")

// Look beyond calls, e.g. SQL kept in slices. Stop at the outer constant
// expression so the parts of a joined statement are not separate statements.
func (a *Audit) Walk(file *ast.File, info *types.Info) {
	ast.Inspect(file, func(n ast.Node) bool {
		switch n.(type) {
		case *ast.BasicLit, *ast.BinaryExpr:
			value := info.Types[n.(ast.Expr)].Value
			if value == nil || value.Kind() != constant.String {
				return true
			}
			q := constant.StringVal(value)
			if auditStart.MatchString(q) {
				a.Add(a.Site(a.Files.Position(n.Pos())), q, true)
			}
			return false
		}
		return true
	})
}

// Query the real connection. Passing EXPLAIN to the wrapper would translate
// EXPLAIN too, changing rules that depend on the first token of the statement.
func auditExplain(ctx context.Context, db remote, query string) error {
	list, err := tokens(query)
	if err != nil {
		return err
	}
	count := 0
	for i, tok := range list {
		if tok.op(";") && i+1 < len(list) {
			return errors.New("multiple statements")
		}
		if tok.op("?") {
			if i+1 < len(list) && list[i+1].kind == number && !list[i+1].spaced {
				n, err := strconv.Atoi(list[i+1].text)
				if err != nil || n > 32766 {
					return errors.New("invalid placeholder")
				}
				count = max(count, n)
			} else {
				count++
			}
		}
	}
	args := make([]driver.NamedValue, count)
	for i := range args {
		args[i].Ordinal = i + 1
	}
	rows, err := db.QueryContext(ctx, "EXPLAIN "+query, args)
	if err != nil {
		return err
	}
	values := make([]driver.Value, len(rows.Columns()))
	for {
		err = rows.Next(values)
		if err != nil {
			if errors.Is(err, io.EOF) {
				err = nil
			}
			return errors.Join(err, rows.Close())
		}
	}
}

func auditTranslate(q string, cols *columns) (s *statement, err error) {
	// An isolated fragment can end halfway through a clause.
	defer func() {
		if v := recover(); v != nil {
			err = fmt.Errorf("panic in translate: %v", v)
		}
	}()
	return translate(q, cols)
}

func (a *Audit) Check(t *testing.T, pool *sql.DB) {
	ctx := t.Context()
	link, err := pool.Conn(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer link.Close()
	err = link.Raw(func(raw any) error {
		c := raw.(*conn)
		cols, err := c.texts.load(ctx, c.real)
		if err != nil {
			return err
		}
		fmt.Printf("AUDIT tables=%d\n", len(cols.tables))
		for _, at := range slices.Sorted(maps.Keys(a.Dynamic)) {
			fmt.Printf("DYNAMIC %s %s\n", at, a.Dynamic[at])
		}
		// Text with no resolved caller may be a fragment, obsolete migration
		// or format string. Keep its results separate until source review.
		for q := range a.Queries {
			delete(a.Literal, q)
		}
		for _, group := range []struct {
			name string
			sql  map[string][]string
		}{{"fixed", a.Queries}, {"variant", a.Variants}, {"literal", a.Literal}, {"migration", a.History}} {
			refused, untested := 0, 0
			for _, q := range slices.Sorted(maps.Keys(group.sql)) {
				sites := group.sql[q]
				slices.Sort(sites)
				at := strings.Join(slices.Compact(sites), ",")
				list, _ := tokens(q)
				if slices.ContainsFunc(list[:max(0, len(list)-1)], func(t token) bool { return t.op(";") }) {
					fmt.Printf("MULTIPLE %s %q\n", at, q)
					untested++
					continue
				}
				s, err := auditTranslate(q, cols)
				stage := "translate"
				if err == nil {
					stage = "explain"
					err = auditExplain(ctx, c.real, s.text)
				}
				if err != nil {
					refused++
					fmt.Printf("REFUSED %s %s %s %q %q\n", group.name, at, stage, err.Error(), q)
				} else if group.name == "variant" {
					fmt.Printf("ACCEPTED variant %s %q\n", at, q)
				}
			}
			fmt.Printf("AUDIT %s checked=%d refused=%d multiple=%d\n", group.name, len(group.sql)-untested, refused, untested)
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
}
