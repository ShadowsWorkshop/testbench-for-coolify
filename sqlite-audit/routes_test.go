package database_test

import (
	"fmt"
	"go/ast"
	"go/constant"
	"go/types"
	"maps"
	"slices"
	"strings"

	"app/internal/database"
)

// Follow references to functions and package variables (including handlers
// built by factories). This finds possible callers, not runtime frequencies.
func routes(a *database.Audit, c *collector) {
	parents := map[string][]string{}
	roots := map[string][]string{}
	owners := map[string]string{}
	key := func(obj types.Object) string {
		if obj == nil || obj.Pkg() == nil || !strings.HasPrefix(obj.Pkg().Path(), "app/") {
			return ""
		}
		switch v := obj.(type) {
		case *types.Func:
			return v.Origin().FullName()
		case *types.Var:
			if v.Parent() == obj.Pkg().Scope() {
				return obj.Pkg().Path() + "." + obj.Name()
			}
		}
		return ""
	}
	for _, p := range c.packages {
		refs := func(body ast.Node, visit func(string)) {
			ast.Inspect(body, func(n ast.Node) bool {
				if id, ok := n.(*ast.Ident); ok {
					if name := key(p.Uses[id]); name != "" {
						visit(name)
					}
				}
				return true
			})
		}
		inspect := func(owner string, body ast.Node) {
			if owner == "" {
				return
			}
			refs(body, func(name string) {
				if name != owner {
					parents[name] = append(parents[name], owner)
				}
			})
			ast.Inspect(body, func(n ast.Node) bool {
				call, ok := n.(*ast.CallExpr)
				if !ok {
					return true
				}
				at := a.Site(c.files.Position(call.Pos()))
				if _, ok := a.Dynamic[at]; ok {
					owners[at] = owner
				}
				_, id := p.callee(call)
				if id == nil || len(call.Args) < 2 {
					return true
				}
				name := id.Name
				switch {
				case strings.HasPrefix(at, "routes/") && slices.Contains([]string{"Handle", "HandleSlow", "Read", "Get", "Write", "Webhook", "Post", "Patch", "Delete", "Put"}, name):
				case strings.HasPrefix(at, "internal/jobs/") && strings.HasPrefix(name, "Register"):
				case strings.HasPrefix(at, "internal/mcp/") && name == "register":
				case name == "command" && strings.HasPrefix(at, "internal/scheduler/"):
				default:
					return true
				}
				v := p.Types[call.Args[0]].Value
				if v == nil || v.Kind() != constant.String {
					return true
				}
				label := constant.StringVal(v)
				if strings.HasPrefix(at, "routes/api") && strings.HasPrefix(label, "/") {
					label = "GET " + label
				}
				if strings.HasPrefix(at, "internal/mcp/") {
					label = "MCP " + label
				}
				for _, arg := range call.Args[1:] {
					refs(arg, func(target string) { roots[target] = append(roots[target], label) })
				}
				return true
			})
		}
		for _, file := range p.files {
			for _, d := range file.Decls {
				switch d := d.(type) {
				case *ast.FuncDecl:
					if d.Body != nil {
						inspect(key(p.Defs[d.Name]), d.Body)
					}
				case *ast.GenDecl:
					for _, spec := range d.Specs {
						if v, ok := spec.(*ast.ValueSpec); ok && len(v.Names) == 1 {
							inspect(key(p.Defs[v.Names[0]]), v)
						}
					}
				}
			}
		}
	}
	for _, at := range slices.Sorted(maps.Keys(a.Dynamic)) {
		level := []string{owners[at]}
		seen, hits := map[string]bool{}, map[string]bool{}
		for depth := 0; depth < 12 && len(level) > 0 && len(hits) == 0; depth++ {
			var next []string
			for _, fn := range level {
				if seen[fn] {
					continue
				}
				seen[fn] = true
				next = append(next, parents[fn]...)
				for _, r := range roots[fn] {
					hits[r] = true
				}
			}
			level = next
		}
		found := slices.Sorted(maps.Keys(hits))
		fmt.Printf("CALLERS %s\t%s\t%d\t%s\n", at, owners[at], len(found), strings.Join(found[:min(len(found), 5)], " | "))
	}
}
