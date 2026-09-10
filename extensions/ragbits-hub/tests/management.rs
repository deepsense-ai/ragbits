#![cfg(unix)]
use std::{os::unix::fs::PermissionsExt, process::Command};

#[test]
fn registered_servers_use_separate_clients_and_unregister_does_not_stop_them() {
    let tmp = tempfile::tempdir().unwrap();
    let home = tmp.path().join("hub");
    let trace = tmp.path().join("trace");
    let client = tmp.path().join("ragbits");
    std::fs::write(
        &client,
        "#!/bin/sh\nprintf '%s\\n' \"$RAGBITS_HOME\" \"$@\" >> \"$HUB_TEST_TRACE\"\n",
    )
    .unwrap();
    std::fs::set_permissions(&client, std::fs::Permissions::from_mode(0o700)).unwrap();
    let run = |args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_ragbits-hub"))
            .arg("--home")
            .arg(&home)
            .arg("--ragbits")
            .arg(&client)
            .env("HUB_TEST_TRACE", &trace)
            .env("RAGBITS_REMOTE", "unrelated")
            .args(args)
            .output()
            .unwrap()
    };
    for name in ["one", "two"] {
        assert!(run(&["register", name, &format!("https://{name}.example")]).status.success());
    }
    assert!(!run(&["register", "one", "https://replacement.example"]).status.success());
    assert!(run(&["status"]).status.success());
    assert!(run(&["stop", "two", "project-two"]).status.success());
    let output = std::fs::read_to_string(&trace).unwrap();
    assert!(output.contains(home.join("clients/one").to_str().unwrap()));
    assert!(output.contains(home.join("clients/two").to_str().unwrap()));
    assert!(output.contains("stop\nproject-two\n--remote\ntwo\n"));
    let config: toml::Value =
        std::fs::read_to_string(home.join("clients/one/config.toml")).unwrap().parse().unwrap();
    assert_eq!(config["remotes"]["one"]["url"].as_str(), Some("https://one.example"));
    assert!(run(&["unregister", "one"]).status.success());
    assert_eq!(std::fs::read_to_string(&trace).unwrap(), output);
    assert!(!home.join("clients/one").exists());
    assert!(home.join("clients/two").exists());
    assert!(!run(&["status", "one"]).status.success());
}
