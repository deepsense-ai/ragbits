//! Recipes: the abilities `ragbits init --recipes a,b` adds to a new project. The format, and every
//! rule checked here, is `recipes/README.md`. `recipe_source` says where they come from.

use std::collections::BTreeMap;

use anyhow::{bail, ensure, Context, Result};
use serde::Deserialize;

use crate::rb2_version;
use crate::scaffold::FRAMEWORKS;

/// `recipes/__init__.py`, which gathers the modules beside it. The launcher's, not a recipe's: its own
/// template lines call it.
const GATHER: &str = include_str!("../assets/templates/recipes/__init__.py.tmpl");

/// Ends each template line that only a project with recipes gets.
const WITH_RECIPES: &str = "  # ragbits:recipes";
/// Ends each template line that only a project without recipes gets.
const WITHOUT_RECIPES: &str = "  # ragbits:no-recipes";

/// The most conversation starters a project's landing page gets from its recipes.
const MAX_STARTERS: usize = 4;

/// A `recipe.toml`, and the files that come with it.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Recipe {
    pub id: String,
    pub title: String,
    pub goal: String,
    pub order: i64,
    /// The oldest Ragbits version it works with.
    pub requires: String,
    pub frameworks: Vec<String>,
    dependencies: Vec<String>,
    extensions: Vec<String>,
    // For the installer and the website; read here only to be checked.
    explain: Vec<String>,
    outfit: String,
    welcome: Welcome,
    #[serde(default)]
    env: Vec<EnvVar>,
    /// By their path in the project.
    #[serde(skip)]
    pub files: BTreeMap<String, String>,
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

    /// Refuse any file but the module and its data. The paths may come from the network.
    fn check_files(&self) -> Result<()> {
        let main = format!("recipes/{}.py", self.module());
        let data = format!("recipes/{}_data/", self.module());
        let plain = |part: &str| {
            !part.is_empty()
                && !part.starts_with('.')
                && part.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '_'))
        };
        let mut seen: Vec<String> = Vec::new();
        for path in self.files.keys() {
            let allowed = *path == main || path.strip_prefix(&data).is_some();
            ensure!(
                allowed && path.split('/').all(plain),
                "recipe {:?} may add only {main} and {data}, not {path:?}",
                self.id
            );
            // Some file systems ignore case.
            let lower = path.to_ascii_lowercase();
            let clash = seen.iter().find(|other| {
                **other == lower
                    || lower.starts_with(&format!("{other}/"))
                    || other.starts_with(&format!("{lower}/"))
            });
            ensure!(clash.is_none(), "{path:?} and {:?} cannot both be written", clash.unwrap());
            seen.push(lower);
        }
        ensure!(self.files.contains_key(&main), "recipe {:?} has no {main}", self.id);
        Ok(())
    }

    pub fn check(&self) -> Result<()> {
        ensure!(
            valid_id(&self.id),
            "id {:?} is not [a-z][a-z0-9-]* without a hyphen at the end",
            self.id
        );
        ensure!(
            rb2_version::satisfies(&self.requires).is_some(),
            "requires {:?} is not a version such as 2.0.0rc3",
            self.requires
        );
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
        ensure!(one_line(&self.goal) && valid_id(&self.outfit), "goal or outfit");
        for id in &self.extensions {
            ensure!(valid_id(&id.replace('_', "-")), "extension {id:?}");
        }
        for requirement in &self.dependencies {
            ensure!(
                one_line(requirement) && !distribution(requirement).is_empty(),
                "dependency {requirement:?}"
            );
        }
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
        self.check_files()
    }

    pub fn supports(&self, framework: &str) -> bool {
        self.frameworks.iter().any(|id| id == framework)
    }
}

/// `[a-z][a-z0-9-]*` without a hyphen at the end.
pub fn valid_id(id: &str) -> bool {
    id.starts_with(|c: char| c.is_ascii_lowercase())
        && !id.ends_with('-')
        && id.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-')
}

/// Text that stays on its line, in a file and in a terminal.
fn one_line(text: &str) -> bool {
    !text.trim().is_empty() && !text.contains(char::is_control)
}

/// A recipe from its folder's name, its `recipe.toml` and its files.
pub fn parse(folder: &str, manifest: &str, files: BTreeMap<String, String>) -> Result<Recipe> {
    let recipe = Recipe { files, ..toml::from_str(manifest)? };
    ensure!(recipe.id == folder, "id {:?} is not the folder's name", recipe.id);
    recipe.check()?;
    Ok(recipe)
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

pub fn check_together(recipes: &[Recipe]) -> Result<()> {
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
pub fn files(recipes: &[Recipe]) -> Vec<(&str, &str)> {
    if recipes.is_empty() {
        return Vec::new();
    }
    let added = recipes.iter().flat_map(|recipe| &recipe.files);
    std::iter::once(("recipes/__init__.py", GATHER))
        .chain(added.map(|(path, text)| (path.as_str(), text.as_str())))
        .collect()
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
    use crate::recipe_source::tests::shipped_recipes;

    pub const MANIFEST: &str = r#"
id = "help-centre"
title = "Help centre"
goal = "A goal."
order = 5
requires = "2.0.0rc1"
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
        parse("help-centre", MANIFEST, module()).expect("the sample is valid")
    }

    fn module() -> BTreeMap<String, String> {
        BTreeMap::from([("recipes/help_centre.py".into(), "TOOLS = []\n".into())])
    }

    /// Every selection the contract asks for: each recipe, each pair, and all of them.
    pub fn selections(framework: &str) -> Vec<Vec<Recipe>> {
        let offered: Vec<Recipe> =
            shipped_recipes().into_iter().filter(|recipe| recipe.supports(framework)).collect();
        let mut picked: Vec<Vec<Recipe>> = offered.iter().map(|r| vec![r.clone()]).collect();
        for (at, first) in offered.iter().enumerate() {
            picked.extend(offered[at + 1..].iter().map(|r| vec![first.clone(), r.clone()]));
        }
        picked.push(offered);
        picked
    }

    #[test]
    fn every_shipped_recipe_is_valid_alone_and_with_the_others() {
        let recipes = shipped_recipes();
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
            ("\"2.0.0rc1\"", "\"soon\""),
            ("\"support\"", "\"../x\""),
            ("\"search\"", "\"../search\""),
            ("httpx>=0.27", ">=0.27"),
            ("A goal.", "A \\u001b[2J goal."),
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
            assert!(parse("help-centre", &manifest, module()).is_err(), "accepted {broken:?}");
        }
        assert!(parse("help-centre", MANIFEST, BTreeMap::new()).is_err(), "no module");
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
