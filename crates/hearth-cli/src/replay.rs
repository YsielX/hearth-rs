//! `hearth-cli replay`: print a saved replay as a turn-by-turn transcript.
//!
//! The replay is re-executed one command at a time. Each command is printed
//! with the shared action wording, followed by the events it caused as the
//! acting player saw them; the board is printed whenever the turn or the
//! player to act changes. A notes file may add text under individual commands,
//! which is how a model's probabilities are shown beside its moves.

use std::error::Error;
use std::io;
use std::path::{Path, PathBuf};

use hearth_app::MatchSession;
use hearth_app::presentation::command_text::command_label;
use hearth_core::{Locale, PlayerCommand, Replay};

use super::{display_command, display_public_event, print_outcome, print_state, required_value};

#[derive(Debug)]
pub(crate) struct ReplayOptions {
    pub data: PathBuf,
    pub replay: PathBuf,
    pub notes: Option<PathBuf>,
    pub locale: Locale,
}

/// Text supplied alongside a replay: lines printed before the game, and at
/// most one note per command, by command index.
#[derive(Default)]
struct Notes {
    header: Vec<String>,
    commands: Vec<Option<String>>,
}

impl Notes {
    fn load(path: &Path) -> Result<Self, Box<dyn Error>> {
        let invalid = |message: &str| {
            io::Error::new(
                io::ErrorKind::InvalidData,
                format!("{}: {message}", path.display()),
            )
        };
        let value: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(path)?)?;
        let list = |key: &str| match value.get(key) {
            None => Ok(Vec::new()),
            Some(serde_json::Value::Array(items)) => Ok(items.clone()),
            Some(_) => Err(invalid(&format!("`{key}` must be an array"))),
        };
        let mut notes = Notes::default();
        for line in list("header")? {
            notes.header.push(
                line.as_str()
                    .ok_or_else(|| invalid("`header` entries must be strings"))?
                    .to_owned(),
            );
        }
        for note in list("commands")? {
            notes.commands.push(match note {
                serde_json::Value::Null => None,
                serde_json::Value::String(text) => Some(text),
                _ => return Err(invalid("`commands` entries must be strings or null").into()),
            });
        }
        Ok(notes)
    }
}

pub(crate) fn parse(
    root: &Path,
    mut args: impl Iterator<Item = String>,
) -> Result<Option<ReplayOptions>, Box<dyn Error>> {
    let mut data = root.join("data");
    let mut replay = None;
    let mut notes = None;
    let mut locale = Locale::EnUs;
    while let Some(argument) = args.next() {
        match argument.as_str() {
            "--data" => data = required_value(&mut args, "--data")?.into(),
            "--notes" => notes = Some(required_value(&mut args, "--notes")?.into()),
            "--locale" => {
                locale = required_value(&mut args, "--locale")?
                    .parse()
                    .map_err(|error: String| io::Error::new(io::ErrorKind::InvalidInput, error))?
            }
            "--help" | "-h" => {
                print_usage();
                return Ok(None);
            }
            value if !value.starts_with('-') && replay.is_none() => replay = Some(value.into()),
            value => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    format!("unknown replay option {value}; use replay --help for usage"),
                )
                .into());
            }
        }
    }
    let Some(replay) = replay else {
        print_usage();
        return Ok(None);
    };
    Ok(Some(ReplayOptions {
        data,
        replay,
        notes,
        locale,
    }))
}

fn print_usage() {
    println!(
        "Usage: hearth-cli replay FILE [--data DIR] [--locale enUS|zhCN|zhTW] [--notes FILE]\n\
         \n\
         Prints the game turn by turn: the board at the start of each turn, every command,\n\
         and the events it caused as the acting player saw them. Hidden information of both\n\
         players is shown.\n\
         \n\
         --notes FILE  JSON {{\"header\": [\"line\", ...], \"commands\": [\"note\" | null, ...]}}.\n\
         \x20             Header lines are printed first; commands[i] is printed under command i."
    );
}

pub(crate) fn run(options: &ReplayOptions) -> Result<(), Box<dyn Error>> {
    let locale = options.locale;
    let replay: Replay = serde_json::from_str(&std::fs::read_to_string(&options.replay)?)?;
    let notes = match &options.notes {
        Some(path) => Notes::load(path)?,
        None => Notes::default(),
    };
    // Start from the replay's own setup with nothing played, then apply its
    // commands one by one.
    let mut opening = replay.clone();
    opening.commands.clear();
    let mut game = MatchSession::from_replay_in_locale(&options.data, locale, &opening)?;

    println!(
        "{}",
        lf!(
            locale,
            "Replay {}: {} commands, seed {}, {} goes first. P1 {}, P2 {}.",
            "回放 {}：{} 条命令，种子 {}，{} 先手。P1 {}，P2 {}。",
            "重播 {}：{} 條命令，種子 {}，{} 先手。P1 {}，P2 {}。",
            options.replay.display(),
            replay.commands.len(),
            replay.seed,
            replay.starting_player,
            replay.classes[0],
            replay.classes[1]
        )
    );
    for line in &notes.header {
        println!("{line}");
    }

    let mut section = None;
    for (index, command) in replay.commands.iter().enumerate() {
        let actor = match command {
            PlayerCommand::ConcedePlayer { player } => *player,
            _ => game.state().input_player(),
        };
        let key = (
            game.state().mulligan.is_some(),
            game.state().turn,
            actor,
        );
        if section != Some(key) {
            section = Some(key);
            print_state(&game, actor, locale);
            println!();
        }
        let view = game.state().player_view(actor);
        let label = game
            .legal_action_options()?
            .iter()
            .find(|action| &action.command == command)
            .map(|action| command_label(&game, &view, action))
            .unwrap_or_else(|| display_command(command));
        println!("{actor}: {label}");
        if let Some(Some(note)) = notes.commands.get(index) {
            for line in note.lines() {
                println!("      {line}");
            }
        }
        let before = game.state().public_history(actor).len();
        game.dispatch(command.clone()).map_err(|error| {
            io::Error::other(format!("command {index} ({command:?}) failed: {error}"))
        })?;
        for record in &game.state().public_history(actor)[before..] {
            if let Some(summary) = display_public_event(&game, actor, &record.event) {
                println!("  {summary}");
            }
        }
    }
    println!();
    match game.state().outcome {
        Some(outcome) => print_outcome(outcome, locale),
        None => println!(
            "{}",
            lt!(
                locale,
                "The replay ends before the game does.",
                "回放在对局结束前终止。",
                "重播在對局結束前終止。"
            )
        ),
    }
    Ok(())
}
