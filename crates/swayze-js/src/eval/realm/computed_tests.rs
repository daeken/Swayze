use super::*;

fn run(realm: &mut Realm, source: &str) -> Result<Completion, EngineFault> {
    let code =
        CompiledScript::compile(source).unwrap_or_else(|e| panic!("compile: {e:?}\n{source}"));
    realm
        .instantiate(&code)
        .unwrap_or_else(|e| panic!("admit: {e:?}\n{source}"))
        .execute()
}

fn normal(realm: &mut Realm, source: &str) {
    assert_eq!(run(realm, source), Ok(Completion::Normal), "{source}");
}

#[test]
fn exact_keys_include_empty_surrogates_nul_and_real_number_spellings() {
    let mut realm = Realm::new();
    normal(
        &mut realm,
        r#"
        function f() {}
        f[''] = 42;
        f['\0'] = 11;
        f['\uD800'] = 21;
        f['\uFFFD'] = 31;
        f['💡'] = 41;
        f['e\u0301'] = 51;
        f['é'] = 61;
        f['01'] = 71;
        f['1'] = 81;
        f[-0] = 91;
        f[1e21] = 101;
        f[1e-7] = 111;
        f[1/0] = 121;
        f[-1/0] = 131;
        f[0/0] = 141;
        f[true] = 151;
        f[false] = 161;
        f[null] = 171;
        f[undefined] = 181;
    "#,
    );
    normal(
        &mut realm,
        r#"
        if (f[''] !== 42 || f['\0'] !== 11 || f['\uD800'] !== 21 || f['\uFFFD'] !== 31) fail;
        if (f['\uD83D\uDCA1'] !== 41 || f['e\u0301'] !== 51 || f['é'] !== 61) fail;
        if (f[1] !== 81 || f['01'] !== 71 || f['0'] !== 91 || f['-0'] !== undefined) fail;
        if (f['1e+21'] !== 101 || f['1e-7'] !== 111) fail;
        if (f.Infinity !== 121 || f['-Infinity'] !== 131 || f.NaN !== 141) fail;
        if (f.true !== 151 || f.false !== 161 || f.null !== 171 || f.undefined !== 181) fail;
        var empty = '';
        if ((f[empty] = 43) !== 43 || f[''] !== 43) fail;
    "#,
    );
}

#[test]
fn order_and_identity_for_get_put_and_member_call() {
    let mut realm = Realm::new();
    normal(
        &mut realm,
        r#"
        function a() {} function b() {}
        function old(x) { 'use strict'; trace = trace * 10 + 4; return x === 7; }
        function newer() { fail; }
        var trace = 0; var selected = a; var name = 'm';
        a.m = old; b.m = newer;
        function base() { trace = trace * 10 + 1; return selected; }
        function key() { trace = trace * 10 + 2; selected = b; return name; }
        function argument() { trace = trace * 10 + 3; a.m = newer; name = 'z'; return 7; }
        if (!(base()[key()])(argument()) || trace !== 1234) fail;
        if (a.m !== newer || b.m !== newer || name !== 'z') fail;
        trace = 0; selected = a; name = 'm';
        if ((base()[key()] = argument()) !== 7 || trace !== 123 || a.m !== 7 || b.m !== newer) fail;
        trace = 0; selected = a; name = 'm';
        if (base()[key()] !== 7 || trace !== 12) fail;
    "#,
    );
}

#[test]
fn exceptional_order_and_unwind_at_both_kinds_of_packets() {
    let mut realm = Realm::new();
    for nullish in ["null", "undefined"] {
        normal(
            &mut realm,
            &format!(
                r#"
            function f() {{}}
            function boom() {{ throw 17; }}
            function rhs() {{ trace = trace * 10 + 3; return 9; }}
            function key() {{ trace = trace * 10 + 2; return f; }}
            function base() {{ trace = trace * 10 + 1; return {nullish}; }}
            var trace = 0; var got = 0;
            try {{ base()[key()](rhs()); }} catch(e) {{ if (e.name === 'TypeError') got = got + 1; }}
            if (trace !== 12 || got !== 1) fail;
            trace = 0;
            try {{ base()[key()] = rhs(); }} catch(e) {{ if (e.name === 'TypeError') got = got + 1; }}
            if (trace !== 123 || got !== 2) fail;
            try {{ {nullish}[boom()](rhs()); }} catch(e) {{ if (e === 17) got = got + 1; }}
            try {{ {nullish}[f] = boom(); }} catch(e) {{ if (e === 17) got = got + 1; }}
            f.m = boom;
            try {{ f['out'] = f['m'](boom()); }} catch(e) {{ if (e === 17) got = got + 1; }}
            if (got !== 5 || trace !== 123 || f.out !== undefined) fail;
            f['out'] = 23;
            if (f.out !== 23) fail;
        "#
            ),
        );
    }
}

#[test]
fn computed_get_and_put_follow_real_inheritance_and_descriptors() {
    let mut realm = Realm::new();
    normal(
        &mut realm,
        r#"
        function f() {} function g() {}
        function method() { 'use strict'; return 11; }
        var functionPrototype = f['constructor']['prototype'];
        functionPrototype['m'] = method;
        if (f['m']() !== 11 || g['m']() !== 11 || functionPrototype['m']() !== 11) fail;
        if (g['constructor']['prototype'] !== functionPrototype || g['unknown'] !== undefined) fail;
        f['m'] = 13;
        if (f.m !== 13 || g.m !== method) fail;
        if (f['prototype']['constructor'] !== f || f.prototype['constructor']() !== undefined) fail;
        f['name'] = 'ignored';
        if (f.name !== 'f') fail;
        function strictSet() { 'use strict'; f['name'] = 'ignored'; }
        var got = false;
        try { strictSet(); } catch(e) { got = e['name'] === 'TypeError'; }
        if (!got) fail;
        f['prototype']['shared'] = method;
        if (f.prototype['shared']() !== 11) fail;
    "#,
    );
}

#[test]
fn parked_keys_and_prepared_receivers_survive_cross_artifact_calls_and_catch() {
    let mut realm = Realm::new();
    normal(
        &mut realm,
        r#"
        function f() {} function g() {}
        function read() { return 'ar' + 'tifact'; }
        function name() { return read.name; }
        function write(o, k, v) { return o[k] = v; }
        function recover() { try { throw 'done'; } catch (e) { g['catch'] = e; return e; } }
        function m(x) { 'use strict'; return x === 'done'; }
        f.m = m;
        var retained = 're' + 'tained';
    "#,
    );
    normal(
        &mut realm,
        r#"
        if ((f[read()] = write(g, name(), recover())) !== 'done') fail;
        if (!(f[(0, retained ? 'm' : '')])(recover())) fail;
        if (f['artifact'] !== 'done' || g['read'] !== 'done' || g['catch'] !== 'done') fail;
        f[retained] = typeof 1;
        f[typeof null] = f[retained];
    "#,
    );
    normal(
        &mut realm,
        "if (f['retained'] !== 'number' || f['object'] !== 'number') fail;",
    );
}

#[test]
fn exact_key_length_and_own_row_frontiers() {
    let mut realm = Realm::new();
    let limit = "💡".repeat(128);
    let above = format!("{limit}x");
    normal(
        &mut realm,
        &format!("function f(){{}} f['{limit}'] = 42; if(f['{limit}'] !== 42) fail;"),
    );
    for expr in [
        format!("f['{above}'];"),
        format!("f['{above}'] = 0;"),
        format!("f['{above}']();"),
    ] {
        let span = Span { start: 1, end: 2 };
        assert_eq!(
            run(&mut realm, &expr),
            Err(EngineFault::ComputedKeyLimitExceeded { span })
        );
    }
    normal(&mut realm, &format!("if(f['{limit}'] !== 42) fail;"));

    // A fresh ordinary function owns three metadata rows. Fill the other 60
    // with distinct names, then consume row 64 with the real empty key.
    let mut realm = Realm::new();
    normal(&mut realm, "function f() {} var alias = f;");
    for i in 0..60 {
        normal(&mut realm, &format!("f[{i}] = {i};"));
    }
    normal(
        &mut realm,
        "f[''] = 19; if (alias[''] !== 19 || f[0] !== 0) fail;",
    );
    assert!(matches!(
        run(&mut realm, "f[60] = 60;"),
        Err(EngineFault::PropertyLimitExceeded { .. })
    ));
    normal(
        &mut realm,
        "alias[''] = 20; if (f[''] !== 20 || f['60'] !== undefined) fail;",
    );
    let mut realm = Realm::new();
    normal(&mut realm, "function f() {}");
    for i in 0..61 {
        normal(&mut realm, &format!("f[{i}] = {i};"));
    }
    assert!(matches!(
        run(&mut realm, "f[''] = 19;"),
        Err(EngineFault::PropertyLimitExceeded { .. })
    ));
    normal(&mut realm, "if (f[''] !== undefined || f[60] !== 60) fail;");
}

#[test]
fn valid_object_keys_stop_without_coercion_and_at_the_correct_boundary() {
    let mut realm = Realm::new();
    normal(
        &mut realm,
        "function f(){} var ran = 0; function arg(){ ran = ran + 1; return 5; }",
    );
    for source in [
        "try { f[f](); } catch (e) { fail; }",
        "f[f.prototype](arg());",
        "f[f] = arg();",
    ] {
        let start = source.find('[').unwrap();
        assert_eq!(
            run(&mut realm, source),
            Err(EngineFault::UnsupportedProperty {
                span: Span {
                    start,
                    end: start + 1
                },
                cause: PropertyFault::ObjectKeyConversion,
            })
        );
    }
    normal(&mut realm, "if (ran !== 1) fail;");
    normal(
        &mut realm,
        "var seen = false; try { f['missing'](arg()); } catch(e) { seen = e.name === 'TypeError'; } if (!seen || ran !== 2) fail;",
    );
    assert!(matches!(
        run(&mut realm, "'a'['length'];"),
        Err(EngineFault::UnsupportedProperty {
            cause: PropertyFault::PrimitiveReceiver,
            ..
        })
    ));
    normal(&mut realm, "if ('a'.length !== 1) fail;");
}

#[test]
fn empty_key_reserve_and_conversion_work_are_atomic() {
    let mut realm = Realm::new();
    let code = CompiledScript::compile("function f() {} if (false) f[''];").unwrap();
    let mut ready = realm.instantiate(&code).unwrap();
    let mut exec = ready.execution();
    let index = parser::COMPUTED_SITE;
    let (span, mode) = exec
        .dot_metadata(None, index)
        .unwrap_or_else(|_| panic!("missing site"));
    let site = DotSite {
        owner: None,
        index,
        span,
        mode,
    };
    let receiver = Operand::Function(FunctionId::User(0));
    let key = Operand::String(StringOperand::Empty);
    let rhs = Operand::Scalar(Value::Number(42.0));
    let scratch = EvalScratch::new();
    let source = scratch.transient(&[]);
    let snapshot = |e: &Execution<'_, '_>| {
        (
            e.heap.test_snapshot(),
            e.realm.strings.used,
            e.realm.strings.chunks.capacity(),
            e.copied,
            e.property_work.0,
            e.heap_requests,
        )
    };
    let lookup = |e: &Execution<'_, '_>| {
        let mut work = Work(PROPERTY_WORK);
        e.heap
            .lookup(
                e.object_receiver(receiver)
                    .unwrap_or_else(|_| panic!("receiver"))
                    .unwrap(),
                &[],
                e.realm.strings.units(),
                &mut work,
            )
            .unwrap();
        PROPERTY_WORK - work.0
    };
    let before = snapshot(&exec);
    for arena in [false, true] {
        assert!(matches!(
            exec.put_computed_with(
                site,
                receiver,
                key,
                rhs,
                source,
                |edit| {
                    if arena {
                        edit.reserve()
                    } else {
                        Err(InstantiateError::AllocationFailed)
                    }
                },
                |_| Err(EvalError::AllocationFailed.into())
            ),
            Err(Stop::Engine(EngineFault::Evaluation(
                EvalError::AllocationFailed
            )))
        ));
        assert_eq!(snapshot(&exec), before);
    }
    let cost = lookup(&exec) + 1 + 4; // actual visited rows + conversion + in-tier insert
    exec.property_work = Work(cost - 1);
    let low = snapshot(&exec);
    assert!(matches!(
        exec.put_computed(site, receiver, key, rhs, source),
        Err(Stop::Engine(EngineFault::PropertyWorkLimitExceeded))
    ));
    assert_eq!(snapshot(&exec), low);
    exec.property_work = Work(cost);
    assert!(exec.put_computed(site, receiver, key, rhs, source).is_ok());
    assert_eq!(exec.property_work.0, 0);
    assert_eq!(exec.copied, 0);
    assert_eq!(exec.realm.strings.used, 0);
    let cost = lookup(&exec) + 1;
    exec.property_work = Work(cost - 1);
    assert!(matches!(
        exec.get_computed(site, receiver, key, source),
        Err(Stop::Engine(EngineFault::PropertyWorkLimitExceeded))
    ));
    assert_eq!(exec.property_work.0, cost - 1);
    exec.property_work = Work(cost);
    assert!(matches!(
        exec.get_computed(site, receiver, key, source),
        Ok(Operand::Scalar(Value::Number(42.0)))
    ));
    assert_eq!(exec.property_work.0, 0);
}

#[test]
fn computed_dead_edges_validate_shape_owner_kind_and_sentinel_before_gdi() {
    use Instruction::*;
    let mut code =
        CompiledScript::compile("var staged; if (false) { null['x'] = (true ? 1 : 2); null.dot; }")
            .unwrap();
    let original = code.instructions.clone();
    let c = parser::COMPUTED_SITE;
    let form = original
        .iter()
        .position(|&op| op == FormComputed(c))
        .unwrap();
    let put = original
        .iter()
        .position(|&op| op == PutComputed(c))
        .unwrap();
    let false_target = original
        .iter()
        .find_map(|&op| match op {
            JumpIfFalse(t) => Some(t),
            _ => None,
        })
        .unwrap();
    let dot = original.iter().position(|&op| op == GetDot(1)).unwrap();
    let mut realm = Realm::new();
    let assert_invalid = |realm: &mut Realm, code: &CompiledScript| {
        assert_eq!(
            realm.instantiate(code).unwrap_err(),
            InstantiateError::InvalidScript
        );
        assert!(realm.state.object.vars.is_empty());
        assert!(realm.artifacts.is_empty());
    };
    for (at, replacement) in [
        (form, FormComputed(1)),
        (form, FormDot(c)),
        (form, FormComputed(c | 0x4000)),
        (put, PutDot(1)),
        (put, PutComputed(super::super::BARE_CALL)),
        (dot, GetComputed(c | 1)),
        (dot, GetDot(0)),
        (false_target, Discard), // Attempts to pop the raw key on the dead RHS edge.
    ] {
        code.instructions[at] = replacement;
        assert_invalid(&mut realm, &code);
        code.instructions[at] = original[at];
    }
    let jump = original
        .iter()
        .position(|&op| matches!(op, JumpIfFalseStatement(_)))
        .unwrap();
    code.instructions[jump] = JumpIfFalseStatement(form + 1); // Enter an unexecuted parked-key floor.
    assert_invalid(&mut realm, &code);
    code.instructions[jump] = original[jump];
    code.dot.sites[0].dot_end += 1;
    assert_invalid(&mut realm, &code);
    code.dot.sites[0].dot_end -= 1;
    assert_eq!(
        realm.instantiate(&code).unwrap().execute(),
        Ok(Completion::Normal)
    );

    let mut realm = Realm::new();
    let mut code =
        CompiledScript::compile("function f() { return 1; null['x'](); } var staged;").unwrap();
    code.dot.sites[0].owner = DOT_ROOT;
    assert_invalid(&mut realm, &code);
}

#[test]
fn cross_frame_live_slot_frontier_counts_the_parked_key_and_receiver() {
    let mut realm = Realm::new();
    let vars = (0..127)
        .map(|i| format!("v{i}"))
        .collect::<Vec<_>>()
        .join(",");
    normal(
        &mut realm,
        &format!(
            "function wide(n) {{ var {vars}; if (n) return wide(n - 1); return 9; }} function f(x) {{ return x; }} f.m = f;"
        ),
    );
    // 31 activations * 128 locals + 3 maximum temporaries in the deepest
    // activation + scalar prefix + one parked key/callee + one packet.
    for body in ["f['m'](wide(30))", "f['out'] = wide(30)"] {
        for prefix in [123, 124] {
            let s = format!("{}({body}){};", "(0+".repeat(prefix), ")".repeat(prefix));
            assert_eq!(
                run(&mut realm, &s),
                if prefix == 123 {
                    Ok(Completion::Normal)
                } else {
                    Err(EngineFault::Evaluation(EvalError::LiveSlotLimitExceeded))
                }
            );
        }
    }
    normal(&mut realm, "if (f.out !== 9 || f.m !== f) fail;");
}

#[test]
fn legacy_and_unimplemented_syntax_stay_excluded() {
    for s in ["s['length']", "s['x'] = 1", "s['x']()", "[1]"] {
        assert_eq!(
            crate::parse_script(s).unwrap_err().span().start,
            s.find('[').unwrap()
        );
    }
    for s in [
        "[1]",
        "f?.['x']",
        "f['x'] += 1",
        "f['x'] ||= 1",
        "f['x']++",
        "f[]",
        "f['x'",
        "f[(1]",
        "f[1)",
    ] {
        assert!(CompiledScript::compile(s).is_err(), "{s}");
    }
}
