//! `include_dir!` embeds the console's `dist/` (`admin_ui`) and the repository's `skills/`
//! (`skills`) and `recipes/` (`recipes`), but on stable Rust it does not tell cargo which files it
//! read, so a rebuilt console or an edited skill never reached a binary whose own sources had not
//! changed. Watching the directories makes `cargo build` pick up every change.

fn main() {
    println!("cargo:rerun-if-changed=../console/dist");
    println!("cargo:rerun-if-changed=../../skills");
    println!("cargo:rerun-if-changed=../../recipes");
}
