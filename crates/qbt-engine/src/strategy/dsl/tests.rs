use super::*;
use serde_json::{Value, json};

const ABOVE: &str = include_str!("../../../../../examples/rules/close-above-open.json");
const SMA_CROSS: &str = include_str!("../../../../../examples/rules/sma-cross.json");
const LEGACY: &str = include_str!("../../../../../examples/close-above-open.json");

#[test]
fn examples_round_trip() {
    for example in [ABOVE, SMA_CROSS] {
        let doc = parse(example).unwrap();
        let serialized = serde_json::to_string(&doc).unwrap();
        let parsed = parse(&serialized).unwrap();
        assert_eq!(parsed, doc);
        assert_eq!(serde_json::to_string(&parsed).unwrap(), serialized);
    }
}

#[test]
fn lowers_both_bar_conditions() {
    let mut rule: BarRule = serde_json::from_str(LEGACY).unwrap();
    let above = parse(ABOVE).unwrap();
    assert_eq!(RuleDocument::from(&rule), above);
    rule.buy_when = Condition::CloseBelowOpen;
    let below = parse(&ABOVE.replace("\"gt\"", "\"lt\"")).unwrap();
    assert_eq!(RuleDocument::from(&rule), below);
}

#[test]
fn rejects_malformed_json_with_a_root_error() {
    for invalid in [
        ABOVE.replace("\"gt\"", "\"xor\""),
        ABOVE.replace("\"gt\"", "\"gt\", \"extra\": 1"),
        ABOVE.replace("\"entry\": {", "\"entry\": { \"extra\": 1,"),
        ABOVE.replace("\"schema\":", "\"extra\": 1, \"schema\":"),
        ABOVE.replace("\"amount\": 100", "\"amount\": \"100\""),
        ABOVE.replace("\"qbt.rule/1\"", "null"),
        ABOVE.replace("\"schema\": \"qbt.rule/1\",", ""),
    ] {
        let errors = parse(&invalid).unwrap_err();
        assert_eq!(errors.len(), 1);
        assert_eq!(errors[0].path, "");
        assert!(!errors[0].message.is_empty());
    }
}

fn example() -> Value {
    serde_json::from_str(ABOVE).unwrap()
}

fn comparison() -> Value {
    json!({"op":"gt", "left":{"op":"const","value":2}, "right":{"op":"const","value":1}})
}

fn with_entry(when: Value) -> Value {
    let mut doc = example();
    doc["entry"]["when"] = when;
    doc
}

fn assert_paths(doc: &Value, paths: &[&str]) -> Vec<RuleError> {
    let errors = parse(&doc.to_string()).unwrap_err();
    assert_eq!(
        errors.iter().map(|e| e.path.as_str()).collect::<Vec<_>>(),
        paths
    );
    errors
}

#[test]
fn reports_each_metadata_error() {
    let mut doc = example();
    doc["schema"] = json!("qbt.rule/2");
    doc["name"] = json!("DCA");
    doc["revision"] = json!(0);
    doc["entry"]["amount"] = json!(0);
    let errors = assert_paths(&doc, &["schema", "name", "revision", "entry.amount"]);
    assert_eq!(
        errors[0].to_string(),
        "schema: Unsupported rule schema 'qbt.rule/2'; this QBT reads qbt.rule/1"
    );
    assert_eq!(errors[1].message, "Rule name DCA is reserved");
}

#[test]
fn checks_operand_and_root_types() {
    let mut doc = example();
    doc["entry"]["when"]["left"] = comparison();
    doc["exit"] = json!({"when": {"op":"field","field":"close"}});
    let errors = assert_paths(&doc, &["entry.when.left", "exit.when"]);
    assert_eq!(errors[0].message, "expected number, found bool");
    assert_eq!(errors[1].message, "expected bool, found number");

    let number = json!({"op":"const","value":1});
    for op in ["and", "or"] {
        let doc = with_entry(json!({"op":op,"args":[comparison(),number]}));
        assert_paths(&doc, &["entry.when.args[1]"]);
    }
    assert_paths(
        &with_entry(json!({"op":"not","arg":number})),
        &["entry.when.arg"],
    );
    assert_paths(&with_entry(number), &["entry.when"]);
}

#[test]
fn checks_argument_count_and_numeric_limits() {
    for len in [1, 17] {
        let doc = with_entry(json!({"op":"and","args":vec![comparison(); len]}));
        assert_paths(&doc, &["entry.when.args"]);
    }

    let mut doc = example();
    doc["entry"]["when"]["left"]["offset"] = json!(10_001);
    doc["entry"]["when"]["right"] = json!({"op":"indicator","spec":{"indicator":"sma","period":0}});
    assert_paths(
        &doc,
        &["entry.when.left.offset", "entry.when.right.spec.period"],
    );

    let mut doc = parse(ABOVE).unwrap();
    let Expr::Gt { right, .. } = &mut doc.entry.when else {
        unreachable!()
    };
    **right = Expr::Const { value: f64::NAN };
    let errors = doc.validate().unwrap_err();
    assert_eq!(errors.len(), 1);
    assert_eq!(errors[0].path, "entry.when.right.value");
}

#[test]
fn limits_depth_from_each_when_root() {
    let mut when = comparison();
    for _ in 0..14 {
        when = json!({"op":"not","arg":when});
    }
    let mut doc = example();
    doc["entry"]["when"] = when.clone();
    doc["exit"] = json!({"when": when});
    parse(&doc.to_string()).unwrap();

    let too_deep = json!({"op":"not","arg":doc["exit"]["when"]});

    let mut entry_doc = example();
    entry_doc["entry"]["when"] = too_deep.clone();
    let entry_path = format!("entry.when{}", ".arg".repeat(15));
    assert_paths(
        &entry_doc,
        &[
            &format!("{entry_path}.left"),
            &format!("{entry_path}.right"),
        ],
    );

    let mut exit_doc = example();
    exit_doc["exit"] = json!({"when": too_deep});
    let exit_path = format!("exit.when{}", ".arg".repeat(15));
    assert_paths(
        &exit_doc,
        &[&format!("{exit_path}.left"), &format!("{exit_path}.right")],
    );
}

#[test]
fn limits_total_nodes_across_entry_and_exit() {
    let group = json!({"op":"or","args":vec![comparison();16]});
    let mut args = vec![group; 5];
    args.push(json!({"op":"not","arg":comparison()}));
    args.push(comparison());
    let mut doc = with_entry(json!({"op":"and","args":args}));
    doc["exit"] = json!({"when":comparison()});
    parse(&doc.to_string()).unwrap();
    doc["entry"]["when"]["args"][6] = json!({"op":"not","arg":comparison()});
    assert_paths(&doc, &["exit.when.right"]);
}

#[test]
fn warm_up_uses_largest_lookback_across_both_trees() {
    assert_eq!(parse(SMA_CROSS).unwrap().warm_up(), 20);
    let mut doc = example();
    doc.as_object_mut().unwrap().remove("position");
    doc["entry"]["when"]["left"]["offset"] = json!(3);
    let parsed = parse(&doc.to_string()).unwrap();
    assert_eq!(parsed.position, PositionPolicy::Accumulate);
    assert_eq!(parsed.warm_up(), 4);
    let sum = json!({
        "op": "add",
        "left": {"op": "field", "field": "volume", "offset": 15},
        "right": {"op": "indicator", "spec": {"indicator": "rsi", "period": 20}, "source": "low"}
    });
    let threshold = json!({"op":"le","left":sum,"right":{"op":"const","value":10}});
    let either = json!({"op":"or","args":[comparison(), threshold]});
    doc["exit"] = json!({"when":{"op":"not","arg":either}});
    assert_eq!(parse(&doc.to_string()).unwrap().warm_up(), 21);
}
