//! Recipes: the abilities `ragbits init --recipes a,b` adds to a new project. The format, and every
//! rule checked here, is `recipes/README.md`; the directory is embedded at build time, so the recipes a
//! binary writes are the ones it was built with.

use std::path::Path;

use anyhow::{bail, ensure, Context, Result};
use include_dir::{include_dir, Dir};
use serde::Deserialize;

use crate::scaffold::{framework_display, FRAMEWORKS};

static RECIPES: Dir<'_> = include_dir!("$CARGO_MANIFEST_DIR/../../recipes");

/// Ends each template line that only a project with recipes gets.
const WITH_RECIPES: &str = "  # ragbits:recipes";
/// Ends each template line that only a project without recipes gets.
const WITHOUT_RECIPES: &str = "  # ragbits:no-recipes";

/// The most conversation starters a project's landing page gets from its recipes.
const MAX_STARTERS: usize = 4;

/// A `recipe.toml`.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Recipe {
    pub id: String,
    pub title: String,
    pub goal: String,
    order: i64,
    pub frameworks: Vec<String>,
    dependencies: Vec<String>,
    extensions: Vec<String>,
    // For the installer and the website; read here only to be checked.
    explain: Vec<String>,
    outfit: String,
    welcome: Welcome,
    #[serde(default)]
    env: Vec<EnvVar>,
}

#[derive(Debug, Clone, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
struct Welcome {
    title: String,
    message: String,
    conversation_starters: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EnvVar {
    pub name: String,
    pub description: String,
    required: bool,
    secret: bool,
    offline: Option<String>,
}

impl EnvVar {
    fn field(&self) -> String {
        self.name.to_lowercase()
    }
}

impl Recipe {
    fn module(&self) -> String {
        self.id.replace('-', "_")
    }

    /// The files the recipe adds, by their path in the project.
    fn files(&self) -> Result<Vec<(String, &'static [u8])>> {
        let folder =
            RECIPES.get_dir(&self.id).with_context(|| format!("no recipe folder {:?}", self.id))?;
        let (main, data) = (format!("{}.py", self.module()), format!("{}_data/", self.module()));
        let mut files = Vec::new();
        for (path, contents) in walk(folder) {
            let relative = path.strip_prefix(&format!("{}/", self.id)).unwrap_or(&path);
            if matches!(relative, "recipe.toml" | "page.md") {
                continue;
            }
            ensure!(
                relative == main || relative.starts_with(&data),
                "recipe {:?} may add only {main} and {data}, not {relative}",
                self.id
            );
            files.push((format!("recipes/{relative}"), contents));
        }
        ensure!(
            files.iter().any(|(path, _)| *path == format!("recipes/{main}")),
            "recipe {:?} has no {main}",
            self.id
        );
        Ok(files)
    }

    fn check(&self) -> Result<()> {
        let id_ok = self.id.starts_with(|c: char| c.is_ascii_lowercase())
            && !self.id.ends_with('-')
            && self.id.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-');
        ensure!(id_ok, "id {:?} is not [a-z][a-z0-9-]* without a hyphen at the end", self.id);
        // Both are written into the installer's shell script.
        let plain = |text: &str| {
            text.chars()
                .all(|c| (' '..='~').contains(&c) && !matches!(c, '|' | '\\' | '`' | '$' | '"'))
        };
        ensure!(self.title.len() <= 22 && plain(&self.title), "title {:?}", self.title);
        ensure!(matches!(self.explain.len(), 2 | 3), "explain needs 2 or 3 lines");
        for line in &self.explain {
            ensure!(line.len() <= 48 && plain(line), "explain line {line:?}");
        }
        ensure!(!self.goal.trim().is_empty() && !self.outfit.is_empty(), "goal or outfit is empty");
        for framework in &self.frameworks {
            ensure!(
                FRAMEWORKS.iter().any(|(id, _, _)| id == framework),
                "unknown framework {framework:?}"
            );
        }
        ensure!(self.supports("pydantic_ai"), "frameworks must include pydantic_ai");
        let Welcome { title, message, conversation_starters } = &self.welcome;
        ensure!(
            one_line(title) && one_line(message) && message.chars().count() <= 160,
            "welcome title and message are one line each, the message at most 160 characters"
        );
        ensure!(
            (1..=MAX_STARTERS).contains(&conversation_starters.len()),
            "welcome needs 1 to {MAX_STARTERS} conversation_starters"
        );
        for EnvVar { name, description, .. } in &self.env {
            ensure!(
                name.starts_with(|c: char| c.is_ascii_uppercase())
                    && name
                        .chars()
                        .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_'),
                "env name {name:?} is not [A-Z][A-Z0-9_]*"
            );
            ensure!(
                one_line(description)
                    && !description.contains("\"\"\"")
                    && !description.contains('\\')
                    && !description.ends_with('"'),
                "the description of {name} does not fit a docstring"
            );
        }
        self.files()?;
        Ok(())
    }

    pub fn supports(&self, framework: &str) -> bool {
        self.frameworks.iter().any(|id| id == framework)
    }
}

fn one_line(text: &str) -> bool {
    !text.trim().is_empty() && !text.contains(['\n', '\r'])
}

/// Every file under `dir` by its path in `recipes/`, without what a checkout leaves there.
fn walk(dir: &'static Dir<'static>) -> Vec<(String, &'static [u8])> {
    let name = |path: &Path| path.file_name().unwrap_or_default().to_string_lossy().into_owned();
    let mut files: Vec<_> = dir
        .files()
        .filter(|file| !name(file.path()).starts_with('.') && !name(file.path()).ends_with(".pyc"))
        .map(|file| (file.path().to_string_lossy().replace('\\', "/"), file.contents()))
        .collect();
    for sub in dir.dirs() {
        if !name(sub.path()).starts_with('.') && name(sub.path()) != "__pycache__" {
            files.extend(walk(sub));
        }
    }
    files
}

fn parse(folder: &str, manifest: &str) -> Result<Recipe> {
    let recipe: Recipe = toml::from_str(manifest)?;
    ensure!(recipe.id == folder, "id {:?} is not the folder's name", recipe.id);
    recipe.check()?;
    Ok(recipe)
}

/// Every embedded recipe, in list order.
pub fn all() -> Result<Vec<Recipe>> {
    let mut recipes = Vec::new();
    for dir in RECIPES.dirs() {
        let Some(manifest) = dir.get_file(dir.path().join("recipe.toml")) else { continue };
        let folder = dir.path().to_string_lossy();
        let text = manifest.contents_utf8().context("recipe.toml is not UTF-8")?;
        recipes.push(parse(&folder, text).with_context(|| format!("recipe {folder:?}"))?);
    }
    recipes.sort_by_key(|recipe| recipe.order);
    Ok(recipes)
}

/// Parse a comma-separated `--recipes` list, dropping repeats and refusing an unknown recipe or one
/// that does not work with `framework`. The result is in list order, whatever order was typed.
pub fn choose(list: &str, framework: &str) -> Result<Vec<Recipe>> {
    let mut known = all()?;
    let ids: Vec<&str> = list.split(',').map(str::trim).filter(|id| !id.is_empty()).collect();
    for id in &ids {
        let Some(recipe) = known.iter().find(|recipe| recipe.id == *id) else {
            let offered: String =
                known.iter().map(|r| format!("\n  {}: {}", r.id, r.goal)).collect();
            bail!("unknown recipe {id:?}; ragbits init offers:{offered}");
        };
        if !recipe.supports(framework) {
            bail!(
                "recipe {id:?} does not support {} ({framework}); it works with {}",
                framework_display(framework),
                recipe.frameworks.join(", ")
            );
        }
    }
    known.retain(|recipe| ids.contains(&recipe.id.as_str()));
    check_together(&known)?;
    Ok(known)
}

/// The distribution a requirement such as `Rb2_Slack[socket]>=1` names, in its normal form.
fn distribution(requirement: &str) -> String {
    requirement
        .trim()
        .chars()
        .take_while(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
        .map(|c| if matches!(c, '_' | '.') { '-' } else { c.to_ascii_lowercase() })
        .collect()
}

fn check_together(recipes: &[Recipe]) -> Result<()> {
    let mut requirements: Vec<String> = Vec::new();
    let mut variables: Vec<&EnvVar> = Vec::new();
    for recipe in recipes {
        let extensions = recipe.extensions.iter().map(|id| extension_distribution(id));
        for requirement in extensions.chain(recipe.dependencies.iter().cloned()) {
            match requirements.iter().find(|r| distribution(r) == distribution(&requirement)) {
                Some(seen) if *seen != requirement => bail!(
                    "recipe {:?} needs {requirement:?}, and {seen:?} is already needed",
                    recipe.id
                ),
                Some(_) => {}
                None => requirements.push(requirement),
            }
        }
        for variable in &recipe.env {
            match variables.iter().find(|v| v.field() == variable.field()) {
                Some(seen) if *seen != variable => {
                    bail!("two recipes describe {} differently", variable.name)
                }
                Some(_) => {}
                None => variables.push(variable),
            }
        }
    }
    for pair in recipes.windows(2) {
        ensure!(pair[0].order != pair[1].order, "recipes share the order {}", pair[0].order);
    }
    Ok(())
}

/// The distribution of an extension: `auth_google` is `rb2-auth-google`.
pub fn extension_distribution(id: &str) -> String {
    format!("rb2-{}", id.replace('_', "-"))
}

/// The extensions the recipes need, each once.
pub fn extensions(recipes: &[Recipe]) -> Vec<&str> {
    unique(recipes.iter().flat_map(|recipe| &recipe.extensions))
}

/// The other requirements the recipes add, each once.
pub fn dependencies(recipes: &[Recipe]) -> Vec<&str> {
    unique(recipes.iter().flat_map(|recipe| &recipe.dependencies))
}

fn unique<'a>(items: impl Iterator<Item = &'a String>) -> Vec<&'a str> {
    let mut seen: Vec<&str> = Vec::new();
    for item in items {
        if !seen.contains(&item.as_str()) {
            seen.push(item);
        }
    }
    seen
}

/// The variables the recipes read, each once.
fn variables(recipes: &[Recipe]) -> Vec<&EnvVar> {
    let mut seen: Vec<&EnvVar> = Vec::new();
    for variable in recipes.iter().flat_map(|recipe| &recipe.env) {
        if !seen.contains(&variable) {
            seen.push(variable);
        }
    }
    seen
}

/// The variables the user still has to set for the recipes to do their job.
pub fn required(recipes: &[Recipe]) -> Vec<&EnvVar> {
    variables(recipes).into_iter().filter(|variable| variable.required).collect()
}

/// The `recipes/` package of the project; empty when none was picked.
pub fn files(recipes: &[Recipe]) -> Result<Vec<(String, &'static [u8])>> {
    if recipes.is_empty() {
        return Ok(Vec::new());
    }
    let gather = RECIPES.get_file("__init__.py").context("recipes/__init__.py is not embedded")?;
    let mut files = vec![("recipes/__init__.py".to_string(), gather.contents())];
    for recipe in recipes {
        files.extend(recipe.files()?);
    }
    Ok(files)
}

/// Keep the template lines meant for this project, without their markers.
pub fn resolve_markers(template: &str, with_recipes: bool) -> String {
    let (keep, drop) = if with_recipes {
        (WITH_RECIPES, WITHOUT_RECIPES)
    } else {
        (WITHOUT_RECIPES, WITH_RECIPES)
    };
    template
        .split_inclusive('\n')
        .filter(|line| !line.trim_end_matches('\n').ends_with(drop))
        .map(|line| match line.trim_end_matches('\n').strip_suffix(keep) {
            Some(code) => format!("{code}\n"),
            None => line.to_string(),
        })
        .collect()
}

fn combined_welcome(recipes: &[Recipe]) -> Option<Welcome> {
    if let [only] = recipes {
        return Some(only.welcome.clone());
    }
    let welcomes: Vec<&Welcome> = recipes.iter().map(|recipe| &recipe.welcome).collect();
    let messages: Vec<&str> = welcomes.iter().map(|w| w.message.as_str()).collect();
    let starters = (0..MAX_STARTERS)
        .flat_map(|turn| welcomes.iter().filter_map(move |w| w.conversation_starters.get(turn)));
    (!recipes.is_empty()).then(|| Welcome {
        title: "What can I help with?".into(),
        message: messages.join(" "),
        conversation_starters: starters.take(MAX_STARTERS).cloned().collect(),
    })
}

/// A JSON string literal, which is a Python one too.
fn literal(text: &str) -> String {
    serde_json::Value::from(text).to_string()
}

/// Put `value` in place of the default of a `Welcome` field, up to the field's docstring.
fn set_default(config: &str, field: &str, value: &str) -> Result<String> {
    let start = config
        .find(field)
        .map(|at| at + field.len())
        .with_context(|| format!("config.py.tmpl lost {field:?}"))?;
    let end = config[start..]
        .find("\n    \"\"\"")
        .map(|at| start + at)
        .with_context(|| format!("config.py.tmpl has no docstring after {field:?}"))?;
    Ok(format!("{}{value}{}", &config[..start], &config[end..]))
}

fn insert_before(text: &str, anchor: &str, added: &str) -> Result<String> {
    let at = text.find(anchor).with_context(|| format!("a template lost {anchor:?}"))?;
    Ok(format!("{}{added}{}", &text[..at], &text[at..]))
}

fn bound(config: &str, variable: &EnvVar) -> bool {
    config.contains(&format!("rb2.Env(\"{}\")", variable.name))
}

/// `config.py` with the recipes' welcome text and a field for each variable it does not bind yet.
pub fn config(rendered: &str, recipes: &[Recipe]) -> Result<String> {
    let Some(welcome) = combined_welcome(recipes) else { return Ok(rendered.to_string()) };
    let starters: String = welcome
        .conversation_starters
        .iter()
        .map(|starter| format!("        {},\n", literal(starter)))
        .collect();
    let mut config = set_default(rendered, "    title: str = ", &literal(&welcome.title))?;
    config = set_default(&config, "    message: str = ", &literal(&welcome.message))?;
    config = set_default(
        &config,
        "    conversation_starters: list[str] = ",
        &format!("[\n{starters}    ]"),
    )?;
    for variable in variables(recipes) {
        if bound(rendered, variable) {
            continue;
        }
        let field = variable.field();
        ensure!(
            !rendered.contains(&format!("\n    {field}: ")),
            "{} would replace config.py's own {field}",
            variable.name
        );
        let secret = if variable.secret { ", rb2.Secret()" } else { "" };
        let declared = format!(
            "    {field}: Annotated[str | None, rb2.Env(\"{}\"){secret}] = None\n    \"\"\"{}\"\"\"\n",
            variable.name, variable.description
        );
        config = if variable.secret {
            insert_before(&config, "\n\nclass Config(", &format!("\n{declared}"))?
        } else {
            insert_before(&config, "    welcome: Welcome\n", &format!("{declared}\n"))?
        };
    }
    Ok(config)
}

/// `.env.example` with a commented line for each variable `config` (config.py before
/// [`config()`]) does not bind.
pub fn env_example(rendered: &str, config: &str, recipes: &[Recipe]) -> Result<String> {
    let lines: String = variables(recipes)
        .into_iter()
        .filter(|variable| !bound(config, variable))
        .map(|variable| {
            let need = if variable.required { "Required" } else { "Optional" };
            format!("# {need}: {}\n# {}=\n", variable.description, variable.name)
        })
        .collect();
    if lines.is_empty() {
        return Ok(rendered.to_string());
    }
    insert_before(rendered, "# --- local development ---", &format!("# --- recipes ---\n{lines}\n"))
}

#[cfg(test)]
pub mod tests {
    use super::*;

    const MANIFEST: &str = r#"
id = "help-centre"
title = "Help centre"
goal = "A goal."
order = 5
frameworks = ["pydantic_ai"]
dependencies = ["httpx>=0.27"]
extensions = ["auth_google", "search"]
explain = ["One.", "Two."]
outfit = "support"
[welcome]
title = "Say \"hi\""
message = "Zażółć {{name}}."
conversation_starters = ["a1", "a2", "a3"]
[[env]]
name = "SLACK_BOT_TOKEN"
description = "The bot's token."
required = true
secret = true
[[env]]
name = "SLACK_TEAM_ID"
description = "The workspace."
required = false
secret = false
[[env]]
name = "OPENAI_API_KEY"
description = "Bound by the template."
required = true
secret = true
"#;

    /// A recipe that uses every part of the manifest, which no shipped one does.
    pub fn sample() -> Recipe {
        parse("help-centre", MANIFEST).expect("the sample is valid")
    }

    /// Every selection the contract asks for: each recipe, each pair, and all of them.
    pub fn selections(framework: &str) -> Vec<Vec<Recipe>> {
        let offered: Vec<Recipe> =
            all().unwrap().into_iter().filter(|recipe| recipe.supports(framework)).collect();
        let mut picked: Vec<Vec<Recipe>> = offered.iter().map(|r| vec![r.clone()]).collect();
        for (at, first) in offered.iter().enumerate() {
            picked.extend(offered[at + 1..].iter().map(|r| vec![first.clone(), r.clone()]));
        }
        picked.push(offered);
        picked
    }

    #[test]
    fn every_embedded_recipe_is_valid_alone_and_with_the_others() {
        let recipes = all().expect("every manifest and folder follows recipes/README.md");
        assert!(!recipes.is_empty());
        check_together(&recipes).expect("the whole set can be picked at once");
        let sources = include_str!("../assets/templates/pyproject.toml.tmpl");
        for recipe in &recipes {
            let needed = recipe.extensions.iter().map(|id| extension_distribution(id));
            for name in needed.chain(recipe.dependencies.iter().map(|d| distribution(d))) {
                assert!(
                    !name.starts_with("rb2") || sources.contains(&format!("\n{name} = {{")),
                    "{} needs {name}, which a project cannot resolve",
                    recipe.id
                );
            }
        }
    }

    #[test]
    fn a_manifest_that_breaks_the_format_is_refused() {
        for (valid, broken) in [
            ("order = 5", "order = 5\ncolour = \"red\""),
            ("order = 5", ""),
            ("order = 5", "order = \"5\""),
            ("id = \"help-centre\"", "id = \"other\""),
            ("title = \"Help centre\"", "title = \"Help centre for everyone\""),
            ("title = \"Help centre\"", "title = \"Help $centre\""),
            ("[\"pydantic_ai\"]", "[\"openai_agents\"]"),
            ("[\"pydantic_ai\"]", "[\"pydantic_ai\", \"langchain\"]"),
            ("[\"One.\", \"Two.\"]", "[\"One.\"]"),
            ("[\"a1\", \"a2\", \"a3\"]", "[]"),
            ("Zażółć {{name}}.", "two\\nlines"),
            ("\"SLACK_TEAM_ID\"", "\"slack_team_id\""),
            ("The workspace.", "The \\\"workspace\\\""),
            ("secret = false", ""),
        ] {
            let manifest = MANIFEST.replacen(valid, broken, 1);
            assert_ne!(manifest, MANIFEST, "{valid:?} is not in the sample");
            assert!(parse("help-centre", &manifest).is_err(), "accepted {broken:?}");
        }
    }

    #[test]
    fn choosing_drops_repeats_and_sorts_and_refuses_with_the_way_out() {
        let ids = |list: &str| -> Vec<String> {
            choose(list, "pydantic_ai").unwrap().into_iter().map(|recipe| recipe.id).collect()
        };
        assert_eq!(
            ids(" help-centre,chat-with-pdfs ,help-centre,"),
            ["chat-with-pdfs", "help-centre"]
        );
        assert!(ids("").is_empty());

        let refusal = choose("help-centre,nope", "pydantic_ai").unwrap_err().to_string();
        assert!(refusal.contains("\"nope\""), "{refusal}");
        for recipe in all().unwrap() {
            assert!(refusal.contains(&format!("{}: {}", recipe.id, recipe.goal)), "{refusal}");
        }
        let refusal = choose("help-centre", "pi").unwrap_err().to_string();
        assert!(refusal.contains("pi") && refusal.contains("pydantic_ai"), "{refusal}");
    }

    #[test]
    fn recipes_that_contradict_each_other_are_refused() {
        let mut other = sample();
        other.order = 6;
        assert!(check_together(&[sample(), other.clone()]).is_ok(), "identical entries are fine");
        other.dependencies = vec!["HTTPX>=0.28".into()];
        assert!(check_together(&[sample(), other]).is_err());
        let mut other = sample();
        other.order = 6;
        other.env[0].required = false;
        assert!(check_together(&[sample(), other]).is_err());
        assert!(check_together(&[sample(), sample()]).is_err(), "one order for two recipes");
    }

    #[test]
    fn the_starters_of_several_recipes_take_turns() {
        let (first, mut second) = (sample(), sample());
        second.welcome.message = "Second.".into();
        second.welcome.conversation_starters = vec!["b1".into()];
        let welcome = combined_welcome(&[first, second]).unwrap();
        assert_eq!(welcome.title, "What can I help with?");
        assert_eq!(welcome.message, "Zażółć {{name}}. Second.");
        assert_eq!(welcome.conversation_starters, ["a1", "b1", "a2", "a3"]);
    }

    #[test]
    fn a_marked_line_is_kept_or_dropped_whole() {
        let template = "a\nb  # ragbits:recipes\n  # ragbits:recipes\nc  # ragbits:no-recipes\n";
        assert_eq!(resolve_markers(template, true), "a\nb\n\n");
        assert_eq!(resolve_markers(template, false), "a\nc\n");
    }
}
