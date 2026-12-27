//! Where `ragbits init` gets its recipes: the site, or the `recipes/` of a source checkout.
//!
//! The site publishes `<site>/recipes/v1/index.json` and one JSON file per recipe version
//! (`recipes/README.md`, "What the site publishes"). A recipe is code that runs on the user's machine, so
//! everything is fetched and checked before the caller writes the first project file. The checksum finds a
//! damaged or mismatched file. It does not protect against a compromised site.

use std::collections::BTreeMap;
use std::fs;
use std::net::IpAddr;
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::{anyhow, bail, ensure, Context, Result};
use reqwest::Url;
use serde::Deserialize;
use sha2::{Digest, Sha256};

use crate::recipes::{self, Recipe};
use crate::scaffold::{find_ragbits_repo, framework_display};
use crate::{dist, rb2_version};

/// Overrides the whole base, `<site>/recipes/v1`. It wins over a checkout too.
const ENV_RECIPES_URL: &str = "RAGBITS_RECIPES_URL";
const FORMAT: u64 = 1;
const MAX_BYTES: usize = 1024 * 1024;

/// A recipe as the list shows it, before its files are fetched.
#[derive(Debug, Clone, Deserialize)]
pub struct Listed {
    pub id: String,
    pub title: String,
    pub goal: String,
    order: i64,
    frameworks: Vec<String>,
    requires: String,
    file: String,
    sha256: String,
    size: usize,
}

impl Listed {
    fn check(&mut self) -> Result<()> {
        ensure!(recipes::valid_id(&self.id), "{:?} is not a recipe id", self.id);
        ensure!(rb2_version::satisfies(&self.requires).is_some(), "requires {:?}", self.requires);
        ensure!(
            self.sha256.len() == 64
                && self.sha256.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')),
            "sha256 {:?}",
            self.sha256
        );
        ensure!(
            self.file == format!("{}-{}.json", self.id, &self.sha256[..16]),
            "file {:?} is not named after its id and checksum",
            self.file
        );
        ensure!(self.size <= MAX_BYTES, "{} is larger than {MAX_BYTES} bytes", self.file);
        // Shown in a terminal.
        for text in [&mut self.title, &mut self.goal, &mut self.requires]
            .into_iter()
            .chain(&mut self.frameworks)
        {
            *text = printable(text);
        }
        Ok(())
    }

    fn supports(&self, framework: &str) -> bool {
        self.frameworks.iter().any(|id| id == framework)
    }

    fn runs_here(&self) -> bool {
        rb2_version::satisfies(&self.requires) == Some(true)
    }
}

/// `text` without the characters that move a terminal's cursor, colour it or reorder its text.
fn printable(text: &str) -> String {
    let reorders = |c| matches!(c, '\u{200e}' | '\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}');
    text.chars().filter(|&c| !c.is_control() && !reorders(c)).collect()
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Published {
    #[serde(rename = "format")]
    _format: u64,
    id: String,
    manifest: Recipe,
    files: BTreeMap<String, String>,
}

enum Source {
    /// Every recipe of the checkout, read and checked. Its packages come from the same checkout, so
    /// `requires` is not compared.
    Checkout(PathBuf, Vec<Recipe>),
    Site(Site, Vec<Listed>),
}

struct Site {
    base: String,
    http: reqwest::Client,
}

/// The recipes that can be picked.
pub struct Catalog(Source);

impl Catalog {
    pub async fn open() -> Result<Catalog> {
        let given = std::env::var(ENV_RECIPES_URL).unwrap_or_default();
        if !given.trim().is_empty() {
            return Catalog::site(&given).await;
        }
        match find_ragbits_repo() {
            Ok(repo) => Catalog::checkout(&repo.join("recipes")),
            Err(_) => Catalog::site(&format!("{}/recipes/v{FORMAT}", dist::site())).await,
        }
    }

    pub fn checkout(directory: &Path) -> Result<Catalog> {
        let wrap = || format!("could not read the recipes in {}", directory.display());
        let mut found = Vec::new();
        for entry in fs::read_dir(directory).with_context(wrap)? {
            let folder = entry?.path();
            let manifest = folder.join("recipe.toml");
            if manifest.is_file() && !only_a_page(&manifest).with_context(wrap)? {
                found.push(read_folder(&folder).with_context(wrap)?);
            }
        }
        found.sort_by_key(|recipe: &Recipe| recipe.order);
        Ok(Catalog(Source::Checkout(directory.to_path_buf(), found)))
    }

    async fn site(base: &str) -> Result<Catalog> {
        let base = base.trim().trim_end_matches('/').to_string();
        let wrap = || format!("could not read the recipes at {}", printable(&base));
        let site = Site::new(&base).with_context(wrap)?;
        let listed = site.index().await.with_context(wrap)?;
        Ok(Catalog(Source::Site(site, listed)))
    }

    pub fn describe(&self) -> String {
        match &self.0 {
            Source::Checkout(directory, _) => directory.display().to_string(),
            Source::Site(site, _) => printable(&site.base),
        }
    }

    /// `(id, title, goal)` of each recipe that works with `framework` and this version, in list order.
    pub fn offered(&self, framework: &str) -> Vec<(&str, &str, &str)> {
        match &self.0 {
            Source::Checkout(_, found) => found
                .iter()
                .filter(|r| r.supports(framework))
                .map(|r| (r.id.as_str(), r.title.as_str(), r.goal.as_str()))
                .collect(),
            Source::Site(_, listed) => listed
                .iter()
                .filter(|r| r.supports(framework) && r.runs_here())
                .map(|r| (r.id.as_str(), r.title.as_str(), r.goal.as_str()))
                .collect(),
        }
    }

    /// Fetch the recipes of a comma-separated `--recipes` list, dropping repeats and refusing one that is
    /// unknown, needs a newer version or does not work with `framework`. The result is in list order,
    /// whatever order was typed.
    pub async fn choose(&self, list: &str, framework: &str) -> Result<Vec<Recipe>> {
        let ids: Vec<&str> = split(list).collect();
        for id in &ids {
            self.check_choice(id, framework)?;
        }
        let picked = match &self.0 {
            Source::Checkout(_, found) => {
                found.iter().filter(|r| ids.contains(&r.id.as_str())).cloned().collect()
            }
            Source::Site(site, listed) => {
                let mut picked = Vec::new();
                for entry in listed.iter().filter(|r| ids.contains(&r.id.as_str())) {
                    let recipe = site.recipe(entry).await;
                    let recipe = recipe.with_context(|| {
                        format!("recipe {:?} from {} was not used", entry.id, printable(&site.base))
                    })?;
                    ensure!(
                        recipe.supports(framework),
                        "recipe {:?} contradicts its listing",
                        entry.id
                    );
                    picked.push(recipe);
                }
                picked
            }
        };
        recipes::check_together(&picked)?;
        Ok(picked)
    }

    fn check_choice(&self, id: &str, framework: &str) -> Result<()> {
        let frameworks = match &self.0 {
            Source::Checkout(_, found) => {
                found.iter().find(|r| r.id == id).map(|r| r.frameworks.clone())
            }
            Source::Site(_, listed) => {
                let entry = listed.iter().find(|r| r.id == id);
                if let Some(newer) = entry.filter(|r| !r.runs_here()) {
                    bail!(
                        "recipe {id:?} needs Ragbits {}, and this launcher is version {}. Update it and run \
                         this again:\n    {}",
                        newer.requires,
                        rb2_version::current(),
                        rb2_version::update_launcher(&dist::site())
                    );
                }
                entry.map(|r| r.frameworks.clone())
            }
        };
        let Some(frameworks) = frameworks else {
            let known: String = self
                .offered(framework)
                .iter()
                .map(|(id, _, goal)| format!("\n  {id}: {goal}"))
                .collect();
            bail!("unknown recipe {id:?}; {} has:{known}", self.describe());
        };
        ensure!(
            frameworks.iter().any(|f| f == framework),
            "recipe {id:?} does not support {} ({framework}); it works with {}",
            framework_display(framework),
            frameworks.join(", ")
        );
        Ok(())
    }
}

/// The ids in a comma-separated list.
pub fn split(list: &str) -> impl Iterator<Item = &str> {
    list.split(',').map(str::trim).filter(|id| !id.is_empty())
}

impl Site {
    fn new(base: &str) -> Result<Site> {
        let url = Url::parse(base).context("not a URL")?;
        let host = url.host_str().unwrap_or_default().trim_matches(['[', ']']);
        let loopback = host == "localhost"
            || host.parse::<IpAddr>().is_ok_and(|address| address.is_loopback());
        ensure!(
            url.scheme() == "https" || (url.scheme() == "http" && loopback),
            "recipes are only downloaded over https"
        );
        let http = reqwest::Client::builder()
            .connect_timeout(Duration::from_secs(5))
            .timeout(Duration::from_secs(20))
            .redirect(reqwest::redirect::Policy::none())
            .build()?;
        Ok(Site { base: base.to_string(), http })
    }

    async fn get(&self, name: &str) -> Result<Vec<u8>> {
        let mut response = self.http.get(format!("{}/{name}", self.base)).send().await?;
        let status = response.status();
        ensure!(!status.is_redirection(), "{name} redirects elsewhere, which is not followed");
        ensure!(status.is_success(), "{name} answered {status}");
        let mut body = Vec::new();
        while let Some(chunk) = response.chunk().await? {
            ensure!(
                body.len() + chunk.len() <= MAX_BYTES,
                "{name} is larger than {MAX_BYTES} bytes"
            );
            body.extend_from_slice(&chunk);
        }
        Ok(body)
    }

    async fn index(&self) -> Result<Vec<Listed>> {
        let body = self.get("index.json").await?;
        let index = parse_format(&body).context("index.json")?;
        let recipes = index.get("recipes").cloned().unwrap_or_default();
        let mut listed: Vec<Listed> = decode(recipes).context("index.json")?;
        for entry in &mut listed {
            entry.check().context("index.json")?;
        }
        listed.sort_by_key(|entry| entry.order);
        Ok(listed)
    }

    async fn recipe(&self, entry: &Listed) -> Result<Recipe> {
        let body = self.get(&entry.file).await?;
        ensure!(
            body.len() == entry.size && format!("{:x}", Sha256::digest(&body)) == entry.sha256,
            "{} does not match the size and checksum in index.json",
            entry.file
        );
        let published: Published = decode(parse_format(&body)?)?;
        let mut recipe = published.manifest;
        ensure!(
            published.id == entry.id && recipe.id == entry.id && recipe.requires == entry.requires,
            "{} is not the recipe index.json lists",
            entry.file
        );
        recipe.files = published.files;
        recipe.check()?;
        Ok(recipe)
    }
}

/// The JSON in `body`, when it is in the format this launcher reads.
fn parse_format(body: &[u8]) -> Result<serde_json::Value> {
    let value: serde_json::Value = serde_json::from_slice(body)?;
    let format = value.get("format").and_then(|format| format.as_u64());
    ensure!(format == Some(FORMAT), "not in format {FORMAT}");
    Ok(value)
}

/// An error may quote the document, and ends up in a terminal.
fn decode<T: serde::de::DeserializeOwned>(value: serde_json::Value) -> Result<T> {
    serde_json::from_value(value).map_err(|error| anyhow!(printable(&error.to_string())))
}

/// `init = false`: the recipe needs edits that `init` does not make, so it is only a page. The site
/// leaves these out of what it publishes.
fn only_a_page(manifest: &Path) -> Result<bool> {
    let manifest: toml::Table = toml::from_str(&fs::read_to_string(manifest)?)?;
    Ok(manifest.get("init").and_then(toml::Value::as_bool) == Some(false))
}

/// A recipe's folder in a checkout, without what running or editing it there leaves behind.
fn read_folder(folder: &Path) -> Result<Recipe> {
    fn walk(directory: &Path, under: &str, files: &mut BTreeMap<String, String>) -> Result<()> {
        for entry in fs::read_dir(directory)? {
            let path = entry?.path();
            let name = path.file_name().unwrap_or_default().to_string_lossy().into_owned();
            let inside = format!("{under}/{name}");
            if name.starts_with('.') || name == "__pycache__" || name.ends_with(".pyc") {
                continue;
            }
            if path.is_dir() {
                walk(&path, &inside, files)?;
            } else {
                let text = fs::read_to_string(&path).with_context(|| path.display().to_string())?;
                files.insert(inside, text);
            }
        }
        Ok(())
    }
    let name = folder.file_name().unwrap_or_default().to_string_lossy().into_owned();
    let mut files = BTreeMap::new();
    walk(folder, "recipes", &mut files)?;
    files.remove("recipes/page.md");
    let manifest = files.remove("recipes/recipe.toml").context("no recipe.toml")?;
    recipes::parse(&name, &manifest, files).with_context(|| format!("recipe {name:?}"))
}

#[cfg(test)]
pub mod tests {
    use super::*;
    use axum::http::{header::LOCATION, StatusCode};
    use axum::response::IntoResponse;
    use serde_json::{json, Value};

    pub fn shipped() -> Catalog {
        let repo = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../recipes");
        Catalog::checkout(&repo).expect("every manifest and folder follows recipes/README.md")
    }

    /// Every recipe of this checkout, in list order.
    pub fn shipped_recipes() -> Vec<Recipe> {
        match shipped().0 {
            Source::Checkout(_, found) => found,
            Source::Site(..) => unreachable!(),
        }
    }

    const FILE: &str = "recipes/help_centre.py";

    fn published() -> Value {
        let manifest: toml::Value = toml::from_str(recipes::tests::MANIFEST).unwrap();
        json!({"format": 1, "id": "help-centre", "manifest": manifest, "files": {FILE: "TOOLS = []\n"}})
    }

    type Files = BTreeMap<String, Vec<u8>>;

    /// What the site serves for one recipe file, with the index entry changed by `entry`.
    fn publish(recipe: &[u8], change: Value) -> Files {
        let sha256 = format!("{:x}", Sha256::digest(recipe));
        let file = format!("help-centre-{}.json", &sha256[..16]);
        let mut entry = json!({
            "id": "help-centre", "title": "Help centre", "goal": "A goal.", "order": 5,
            "frameworks": ["pydantic_ai"], "explain": ["One.", "Two."], "outfit": "support",
            "requires": "2.0.0rc1", "file": file, "sha256": sha256, "size": recipe.len(),
        });
        entry.as_object_mut().unwrap().extend(change.as_object().unwrap().clone());
        let index = json!({"format": 1, "recipes": [entry]});
        Files::from([
            ("index.json".into(), index.to_string().into_bytes()),
            (file, recipe.to_vec()),
        ])
    }

    /// Serve `files` on a loopback port. A value `-> URL` is a redirect.
    async fn serve(files: Files) -> String {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}/recipes/v1", listener.local_addr().unwrap());
        let answer = move |uri: axum::http::Uri| async move {
            match files.get(uri.path().trim_start_matches("/recipes/v1/")) {
                None => StatusCode::NOT_FOUND.into_response(),
                Some(body) => match body.strip_prefix(b"-> ") {
                    Some(to) => {
                        let to = String::from_utf8(to.to_vec()).unwrap();
                        (StatusCode::FOUND, [(LOCATION, to)]).into_response()
                    }
                    None => body.clone().into_response(),
                },
            }
        };
        let app = axum::Router::new().fallback(answer);
        tokio::spawn(async move { axum::serve(listener, app).await });
        base
    }

    async fn pick(files: Files) -> Result<Vec<Recipe>> {
        let base = serve(files).await;
        Catalog::site(&base).await?.choose("help-centre", "pydantic_ai").await
    }

    async fn refusal(files: Files) -> String {
        format!("{:#}", pick(files).await.expect_err("must refuse"))
    }

    #[tokio::test]
    async fn a_published_recipe_is_the_one_in_the_checkout() {
        let recipe = published().to_string();
        let picked = pick(publish(recipe.as_bytes(), json!({"added_later": 1}))).await.unwrap();
        assert_eq!(picked[0].files[FILE], "TOOLS = []\n");
        assert_eq!(picked[0].id, "help-centre");
    }

    /// The two halves of the format: what `bin/recipe_files.py` writes, read by this launcher.
    #[tokio::test]
    async fn what_the_site_builder_writes_is_accepted() {
        let repo = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        let out = tempfile::tempdir().unwrap();
        let v1 = out.path().join("v1");
        // The builder needs tomllib: Python 3.11, from the system or through uv.
        let uv = ["uv", "run", "--no-project", "--python", "3.12", "python"];
        let built = [&["python3"][..], &uv[..]].iter().any(|python| {
            std::process::Command::new(python[0])
                .args(&python[1..])
                .arg(repo.join("bin/recipe_files.py"))
                .args(["--out".as_ref(), v1.as_os_str()])
                .output()
                .is_ok_and(|done| done.status.success())
        });
        assert!(built, "bin/recipe_files.py failed, or neither Python 3.11 nor uv is installed");
        let files: Files = fs::read_dir(&v1)
            .unwrap()
            .map(|entry| entry.unwrap())
            .map(|e| (e.file_name().into_string().unwrap(), fs::read(e.path()).unwrap()))
            .collect();

        let Source::Site(site, listed) = Catalog::site(&serve(files).await).await.unwrap().0 else {
            unreachable!()
        };
        let shipped = shipped_recipes();
        assert_eq!(listed.len(), shipped.len());
        for (entry, source) in listed.iter().zip(&shipped) {
            let recipe = site.recipe(entry).await.unwrap();
            assert_eq!((&recipe.id, &recipe.files), (&source.id, &source.files));
        }
    }

    #[tokio::test]
    async fn bytes_that_are_not_the_listed_ones_are_refused() {
        let recipe = published().to_string();
        let mut files = publish(recipe.as_bytes(), json!({}));
        for (name, body) in &mut files {
            if name != "index.json" {
                *body = recipe.replace("TOOLS = []", "TOOLS = 00").into_bytes();
            }
        }
        assert!(refusal(files).await.contains("does not match the size and checksum"));
        let files = publish(recipe.as_bytes(), json!({"size": recipe.len() + 1}));
        assert!(refusal(files).await.contains("does not match the size and checksum"));
    }

    #[tokio::test]
    async fn an_oversized_answer_is_cut_off() {
        let big = vec![b' '; MAX_BYTES + 1];
        let files = publish(&big, json!({}));
        assert!(refusal(files).await.contains("larger than"), "by its listing");
        let files = publish(&big, json!({"size": 10}));
        assert!(refusal(files).await.contains("larger than"), "by what arrives");
        let index = Files::from([("index.json".into(), big)]);
        assert!(refusal(index).await.contains("larger than"));
    }

    #[tokio::test]
    async fn a_path_outside_the_recipes_own_files_is_refused() {
        for path in [
            "/etc/recipes.py",
            "agent.py",
            "recipes/__init__.py",
            "recipes/other.py",
            "recipes/../agent.py",
            "recipes/help_centre_data/../../agent.py",
            "recipes/help_centre_data//a.md",
            "recipes/help_centre_data/.env",
            "recipes/help_centre_data/.x/a.md",
            "recipes/help_centre_data/a\\..\\b",
            "recipes/help_centre_data/\u{1b}[2J",
            "recipes/help_centre_data/",
            "recipes/HELP_CENTRE.py",
        ] {
            let mut recipe = published();
            recipe["files"][path] = "x".into();
            let refused = refusal(publish(recipe.to_string().as_bytes(), json!({}))).await;
            assert!(refused.contains("may add only"), "{path}: {refused}");
        }
        for (one, two) in [("a.md", "A.md"), ("a", "a/b.md")] {
            let mut recipe = published();
            for name in [one, two] {
                recipe["files"][format!("recipes/help_centre_data/{name}")] = "x".into();
            }
            let refused = refusal(publish(recipe.to_string().as_bytes(), json!({}))).await;
            assert!(refused.contains("cannot both be written"), "{refused}");
        }
    }

    #[tokio::test]
    async fn no_redirect_is_followed() {
        let recipe = published().to_string();
        let elsewhere = serve(publish(recipe.as_bytes(), json!({}))).await;
        let to = format!("-> {elsewhere}/index.json").into_bytes();
        let refused = refusal(Files::from([("index.json".into(), to)])).await;
        assert!(refused.contains("redirects elsewhere"), "{refused}");
    }

    #[tokio::test]
    async fn a_recipe_for_a_newer_version_is_not_offered_and_says_how_to_get_it() {
        // A later launcher may know more: nothing but the listing is read before this refusal.
        let change = json!({"requires": "99.1.0rc3"});
        let base = serve(publish(b"{\"format\": 1, \"new\": true}", change)).await;
        let catalog = Catalog::site(&base).await.unwrap();
        assert!(catalog.offered("pydantic_ai").is_empty());
        let refused = catalog.choose("help-centre", "pydantic_ai").await.unwrap_err().to_string();
        for part in ["99.1.0rc3", &rb2_version::current(), "/init | bash -s -- --install-only"] {
            assert!(refused.contains(part), "{refused}");
        }
    }

    #[tokio::test]
    async fn a_listing_is_checked_and_cannot_drive_the_terminal() {
        let recipe = published().to_string();
        let change = json!({"goal": "A\u{1b}[2J goal\u{202e}\n."});
        let base = serve(publish(recipe.as_bytes(), change)).await;
        let catalog = Catalog::site(&base).await.unwrap();
        assert_eq!(catalog.offered("pydantic_ai"), [("help-centre", "Help centre", "A[2J goal.")]);
        for change in [
            json!({"file": "../x.json"}),
            json!({"id": "../x"}),
            json!({"requires": "soon"}),
            json!({"sha256": "00"}),
        ] {
            refusal(publish(recipe.as_bytes(), change)).await;
        }
        let other =
            Files::from([("index.json".into(), b"{\"format\": 2, \"recipes\": []}".to_vec())]);
        assert!(refusal(other).await.contains("format 1"));
    }

    #[tokio::test]
    async fn only_https_or_this_machine_is_asked() {
        for base in ["http://example.com/recipes/v1", "file:///tmp", "ftp://localhost", "recipes"] {
            assert!(Site::new(base).is_err(), "{base}");
        }
        for base in ["https://example.com/recipes/v1", "http://localhost:1/x", "http://[::1]:1"] {
            assert!(Site::new(base).is_ok(), "{base}");
        }
        let closed = std::net::TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap();
        let error = Catalog::site(&format!("http://{closed}")).await.err().unwrap().to_string();
        assert!(error.contains("could not read the recipes at"), "{error}");
    }

    #[tokio::test]
    async fn choosing_drops_repeats_and_sorts_and_refuses_with_the_way_out() {
        let catalog = shipped();
        let picked =
            catalog.choose(" help-centre,chat-with-pdfs ,help-centre,", "pydantic_ai").await;
        let ids: Vec<String> = picked.unwrap().into_iter().map(|recipe| recipe.id).collect();
        assert_eq!(ids, ["chat-with-pdfs", "help-centre"]);
        assert!(catalog.choose("", "pydantic_ai").await.unwrap().is_empty());

        let refusal =
            catalog.choose("help-centre,nope", "pydantic_ai").await.unwrap_err().to_string();
        assert!(refusal.contains("\"nope\""), "{refusal}");
        for recipe in shipped_recipes() {
            assert!(refusal.contains(&format!("{}: {}", recipe.id, recipe.goal)), "{refusal}");
        }
        let refusal = catalog.choose("help-centre", "pi").await.unwrap_err().to_string();
        assert!(refusal.contains("pi") && refusal.contains("pydantic_ai"), "{refusal}");
    }
}
