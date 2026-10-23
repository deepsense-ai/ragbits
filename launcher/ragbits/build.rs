//! `include_dir!` embeds the console's `dist/` (`admin_ui`), but on stable Rust it does not tell
//! cargo which files it read, so a rebuilt console never reached a binary whose own sources had
//! not changed. Watching the directory makes `cargo build` pick up every console build.

fn main() {
    println!("cargo:rerun-if-changed=../console/dist");
}
