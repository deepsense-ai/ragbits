//! Embeds the wheelhouse `ragbits submit --remote` builds agent images from (@nb/adr/0046): the
//! wheels of `ragbits`, `rb2-auth` and `rb2-db` at this crate's version, taken from the directory
//! `RAGBITS_WHEELHOUSE` names (`mise run ragbits:build` fills one). Without it the binary still builds —
//! `cargo test` and a dev loop need no Python toolchain — but carries an empty wheelhouse, and
//! `ragbits submit --remote` without `--image` says so instead of building.

use std::env;
use std::fs;
use std::path::{Path, PathBuf};

const DISTRIBUTIONS: [&str; 3] = ["ragbits", "rb2.auth", "rb2.db"];

fn main() {
    println!("cargo:rerun-if-env-changed=RAGBITS_WHEELHOUSE");
    let out = PathBuf::from(env::var("OUT_DIR").unwrap()).join("wheelhouse.rs");
    let wheels = match env::var_os("RAGBITS_WHEELHOUSE") {
        Some(dir) => collect(Path::new(&dir)),
        None => Vec::new(),
    };
    let mut source = String::from("pub static WHEELS: &[(&str, &[u8])] = &[\n");
    for path in &wheels {
        let name = path.file_name().unwrap().to_str().unwrap();
        source.push_str(&format!("    ({name:?}, include_bytes!({:?})),\n", path.display()));
    }
    source.push_str("];\n");
    fs::write(&out, source).unwrap();
}

/// Every `.whl` in the directory, after checking it is exactly the three ragbits distributions at
/// this crate's version: the image's ragbits version equals the CLI's by construction, so a
/// wheelhouse that would break that is refused at build time rather than discovered in a cluster.
fn collect(dir: &Path) -> Vec<PathBuf> {
    println!("cargo:rerun-if-changed={}", dir.display());
    let version = env::var("CARGO_PKG_VERSION").unwrap();
    let mut wheels: Vec<PathBuf> = fs::read_dir(dir)
        .unwrap_or_else(|e| panic!("RAGBITS_WHEELHOUSE={}: {e}", dir.display()))
        .filter_map(|entry| entry.ok().map(|e| e.path()))
        .filter(|p| p.extension().is_some_and(|ext| ext == "whl"))
        .collect();
    wheels.sort();
    let mut seen = Vec::new();
    for path in &wheels {
        println!("cargo:rerun-if-changed={}", path.display());
        let file = path.file_name().unwrap().to_str().unwrap();
        let mut parts = file.trim_end_matches(".whl").split('-');
        let (dist, wheel_version) = (parts.next().unwrap_or(""), parts.next().unwrap_or(""));
        if !DISTRIBUTIONS.contains(&dist) {
            panic!("RAGBITS_WHEELHOUSE: {file} is not a ragbits distribution ({DISTRIBUTIONS:?})");
        }
        if wheel_version != version {
            panic!("RAGBITS_WHEELHOUSE: {file} is version {wheel_version}, the ragbits binary is {version}");
        }
        seen.push(dist);
    }
    for dist in DISTRIBUTIONS {
        if !seen.contains(&dist) {
            panic!("RAGBITS_WHEELHOUSE={}: no {dist} wheel", dir.display());
        }
    }
    wheels
}
