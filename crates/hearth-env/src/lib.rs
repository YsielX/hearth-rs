//! A learning-framework-neutral environment adapter for `hearth-rs`.
//!
//! The rules engine remains authoritative and knows nothing about tensor
//! layouts, rewards, episode truncation, or action indices. This crate owns
//! those concerns and never exposes authoritative entity IDs to a policy.

use std::collections::BTreeMap;
use std::path::Path;
use std::rc::Rc;

use hearth_core::{
    CardDefinition, CardRuntime, EntityId, Game, GameError, GameOutcome, PlayerCommand, PlayerId,
    Replay,
};
use hearth_script::{LuaCardRuntime, ScriptLoadError};
use serde::{Deserialize, Serialize};
use thiserror::Error;

mod action;
mod config;
mod entity_refs;
mod history;
mod observation;

pub use action::{ActionKind, ActionObservation};
pub use config::{EnvConfig, MatchConfig};
pub use history::{
    EventEntityObservation, EventEntityRole, EventKind, EventObservation, EventRecordObservation,
    EventWindow, OutcomeObservation, PublicHistory,
};
pub use observation::{
    ChoiceObservation, ChoiceOptionObservation, ChoiceOptionValueObservation, DecisionPhase,
    EntityArea, EntityObservation, EntityRef, HiddenArea, HiddenCardObservation, Observation,
    PlayerObservation, RelativePlayer,
};

use action::encode_action;
use history::ViewerMemory;
use observation::{build_observation, hidden_places};

pub const OBSERVATION_SCHEMA_VERSION: u32 = 9;

/// Operator/training metadata. This is deliberately not part of `Decision`,
/// so a policy cannot mistake implementation source for in-game information.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CardCatalogEntry {
    pub definition: CardDefinition,
    pub lua_path: String,
    pub lua_source: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Decision {
    /// Prevents an action index from an older observation being reused.
    pub id: u64,
    pub actor_seat: u8,
    pub observation: Observation,
    pub actions: Vec<ActionObservation>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Transition {
    /// Rewards use physical seat order `[P1, P2]`.
    pub rewards: [f32; 2],
    pub terminated: bool,
    pub truncated: bool,
    pub outcome: Option<GameOutcome>,
    pub next: Option<Decision>,
}

#[derive(Debug, Error)]
pub enum EnvError {
    #[error(transparent)]
    ScriptLoad(#[from] ScriptLoadError),
    #[error(transparent)]
    Game(#[from] GameError),
    #[error("the episode has already ended")]
    EpisodeEnded,
    #[error("stale decision {received}; current decision is {expected}")]
    StaleDecision { expected: u64, received: u64 },
    #[error("action index {index} is outside 0..{actions}")]
    InvalidActionIndex { index: usize, actions: usize },
    #[error("legal action refers to entity {0} that is absent from the player's view")]
    HiddenActionEntity(EntityId),
    #[error("an episode contains too many observed entities")]
    TooManyObservedEntities,
    #[error("a public event value is too large for the observation schema")]
    PublicEventValueTooLarge,
    #[error("public history rewound from {processed} processed events to {available}")]
    PublicHistoryRewound { processed: usize, available: usize },
    #[error("environment has no active game")]
    MissingGame,
    #[error("heuristic bot: {0}")]
    Bot(String),
}

#[derive(Clone)]
struct CachedDecision {
    public: Decision,
    commands: Vec<PlayerCommand>,
    /// The entity behind each entry of `public.observation.hidden`.
    hidden: Vec<EntityId>,
}

pub struct HearthEnv {
    // The runtime is shared with forks of this environment.
    game: Option<Game<Rc<LuaCardRuntime>>>,
    match_config: MatchConfig,
    env_config: EnvConfig,
    viewers: [ViewerMemory; 2],
    steps: usize,
    next_decision_id: u64,
    current: Option<CachedDecision>,
    truncated: bool,
}

impl HearthEnv {
    pub fn load(
        data_path: impl AsRef<Path>,
        match_config: MatchConfig,
        seed: u64,
        max_steps: usize,
    ) -> Result<Self, EnvError> {
        Self::load_configured(
            data_path,
            match_config,
            seed,
            EnvConfig::with_max_steps(max_steps),
        )
    }

    pub fn load_configured(
        data_path: impl AsRef<Path>,
        match_config: MatchConfig,
        seed: u64,
        env_config: EnvConfig,
    ) -> Result<Self, EnvError> {
        let runtime = LuaCardRuntime::load_dir(data_path)?;
        Self::with_runtime_configured(runtime, match_config, seed, env_config)
    }

    pub fn with_runtime(
        runtime: LuaCardRuntime,
        match_config: MatchConfig,
        seed: u64,
        max_steps: usize,
    ) -> Result<Self, EnvError> {
        Self::with_runtime_configured(
            runtime,
            match_config,
            seed,
            EnvConfig::with_max_steps(max_steps),
        )
    }

    pub fn with_runtime_configured(
        runtime: LuaCardRuntime,
        match_config: MatchConfig,
        seed: u64,
        env_config: EnvConfig,
    ) -> Result<Self, EnvError> {
        let game = build_game(Rc::new(runtime), &match_config, seed)?;
        let mut environment = Self {
            game: Some(game),
            match_config,
            env_config,
            viewers: std::array::from_fn(|_| ViewerMemory::default()),
            steps: 0,
            next_decision_id: 1,
            current: None,
            truncated: false,
        };
        environment.refresh_decision()?;
        Ok(environment)
    }

    pub fn reset(&mut self, seed: u64) -> Result<&Decision, EnvError> {
        self.reset_match(self.match_config.clone(), seed)
    }

    /// Start a fresh match with different decks while retaining the loaded Lua
    /// runtime. This is an environment operation, not a game-rule feature.
    pub fn reset_match(
        &mut self,
        match_config: MatchConfig,
        seed: u64,
    ) -> Result<&Decision, EnvError> {
        let old_game = self.game.take().ok_or(EnvError::MissingGame)?;
        let runtime = old_game.into_runtime();
        self.game = Some(build_game(runtime, &match_config, seed)?);
        self.match_config = match_config;
        self.steps = 0;
        self.truncated = false;
        self.current = None;
        self.viewers = std::array::from_fn(|_| ViewerMemory::default());
        self.refresh_decision()?;
        self.decision().ok_or(EnvError::MissingGame)
    }

    pub fn decision(&self) -> Option<&Decision> {
        self.current.as_ref().map(|decision| &decision.public)
    }

    /// An independent environment at the same decision, for the player to act
    /// to try lines of play in without touching this one. Every card that
    /// player cannot read is dealt again from `seed`; see `Game::fork`. The
    /// fork starts with the same decision id and actions, and each viewer
    /// keeps the entity references and history it had.
    ///
    /// A face the player has seen and followed stays where it is. `guesses`
    /// adds supposed faces for entries of the observation's `hidden` list,
    /// named by their references; a guess never replaces a face the player
    /// knows, and one for any other reference is ignored.
    pub fn fork(&self, seed: u64, guesses: &[(EntityRef, String)]) -> Result<Self, EnvError> {
        let game = self.game.as_ref().ok_or(EnvError::MissingGame)?;
        let actor = game.state().input_player();
        let mut known: BTreeMap<EntityId, String> = self.viewers[actor.index()]
            .cards
            .iter()
            .filter_map(|(id, memory)| Some((*id, memory.card_id.clone()?)))
            .collect();
        if let Some(cached) = &self.current {
            let listed = cached.public.observation.hidden.iter().zip(&cached.hidden);
            for (entry, id) in listed {
                let guess = guesses.iter().find(|(entity, _)| *entity == entry.entity);
                if let Some((_, card)) = guess {
                    known.entry(*id).or_insert_with(|| card.clone());
                }
            }
        }
        Ok(Self {
            game: Some(game.fork(seed, actor, &known)?),
            match_config: self.match_config.clone(),
            env_config: self.env_config.clone(),
            viewers: self.viewers.clone(),
            steps: self.steps,
            next_decision_id: self.next_decision_id,
            current: self.current.clone(),
            truncated: self.truncated,
        })
    }

    /// Training-only intervention. Never change the live match or hand out
    /// the stale pre-intervention legal actions.
    pub fn experiment(
        &self,
        seed: u64,
        cards: &[String],
        extra_mana: u8,
    ) -> Result<Self, EnvError> {
        let mut branch = self.fork(seed, &[])?;
        let game = branch.game.take().ok_or(EnvError::MissingGame)?;
        branch.game = Some(game.with_experimental_offer(cards, extra_mana)?);
        branch.refresh_decision()?;
        Ok(branch)
    }

    /// Uses the same normalized viewer observation consumed by the student.
    /// `known_choices` is the caller's record of this player's earlier inputs.
    pub fn teacher_request(
        &self,
        decision_id: u64,
        known_choices: serde_json::Value,
        allow_concede: bool,
    ) -> Result<hearth_llm::DecisionRequest, EnvError> {
        use serde_json::json;
        let cached = self.current.as_ref().ok_or(EnvError::EpisodeEnded)?;
        if cached.public.id != decision_id {
            return Err(EnvError::StaleDecision {
                expected: cached.public.id,
                received: decision_id,
            });
        }
        let game = self.game.as_ref().ok_or(EnvError::MissingGame)?;
        let mut observation = serde_json::to_value(&cached.public.observation)
            .map_err(|e| EnvError::Bot(e.to_string()))?;
        observation["known_choices"] = known_choices;
        let deck = &self.match_config.decks[cached.public.actor_seat as usize];
        let mut counts = std::collections::BTreeMap::new();
        for id in deck {
            *counts.entry(id).or_insert(0usize) += 1;
        }
        let disabled: Vec<usize> = cached
            .public
            .actions
            .iter()
            .enumerate()
            .filter(|(_, a)| !allow_concede && a.kind == ActionKind::Concede)
            .map(|(i, _)| i)
            .collect();
        let mut position = json!({
            "prompt_version": hearth_llm::PROMPT_VERSION,
            "adapter_version": 1, "card_pack_hash": game.runtime().pack_hash(),
            "viewer": cached.public.actor_seat, "observation": observation,
            "own_starting_deck": counts, "legal_actions": cached.public.actions,
            "disabled_actions": disabled,
            "protocol": "Only observation is player knowledge. Entity references are local to this viewer. Do not choose disabled_actions; concession is disabled for training.",
        });
        fn strings(v: &serde_json::Value, out: &mut std::collections::BTreeSet<String>) {
            match v {
                serde_json::Value::String(s) => {
                    out.insert(s.clone());
                }
                serde_json::Value::Array(a) => {
                    for x in a {
                        strings(x, out);
                    }
                }
                serde_json::Value::Object(m) => {
                    for (k, x) in m {
                        out.insert(k.clone());
                        strings(x, out);
                    }
                }
                _ => {}
            }
        }
        let mut ids = std::collections::BTreeSet::new();
        strings(&position, &mut ids);
        let definitions: std::collections::BTreeMap<_, _> = ids
            .iter()
            .filter_map(|id| game.runtime().definition(id).map(|d| (id, d)))
            .collect();
        position["card_definitions"] = json!(definitions);
        hearth_llm::DecisionRequest::from_position(position, cached.commands.clone())
            .map_err(|e| EnvError::Bot(e.to_string()))
    }

    pub fn heuristic_action(&self, decision_id: u64) -> Result<usize, EnvError> {
        let cached = self.current.as_ref().ok_or(EnvError::EpisodeEnded)?;
        if cached.public.id != decision_id {
            return Err(EnvError::StaleDecision {
                expected: cached.public.id,
                received: decision_id,
            });
        }
        let game = self.game.as_ref().ok_or(EnvError::MissingGame)?;
        let view = game.state().player_view(game.state().input_player());
        let legal = game.legal_action_options()?;
        let command = hearth_bot::choose_action_with_cards(
            hearth_bot::BotDifficulty::Normal,
            &view,
            &legal,
            |id| game.runtime().definition(id),
        )
        .map_err(EnvError::Bot)?;
        cached
            .commands
            .iter()
            .position(|candidate| candidate == &command)
            .ok_or_else(|| {
                EnvError::Bot("selected command is absent from the current decision".into())
            })
    }

    pub fn step(&mut self, decision_id: u64, action_index: usize) -> Result<Transition, EnvError> {
        if self.truncated
            || self
                .game
                .as_ref()
                .ok_or(EnvError::MissingGame)?
                .state()
                .outcome
                .is_some()
        {
            return Err(EnvError::EpisodeEnded);
        }
        let cached = self.current.take().ok_or(EnvError::EpisodeEnded)?;
        if cached.public.id != decision_id {
            let expected = cached.public.id;
            self.current = Some(cached);
            return Err(EnvError::StaleDecision {
                expected,
                received: decision_id,
            });
        }
        let Some(command) = cached.commands.get(action_index).cloned() else {
            let actions = cached.commands.len();
            self.current = Some(cached);
            return Err(EnvError::InvalidActionIndex {
                index: action_index,
                actions,
            });
        };
        self.game
            .as_mut()
            .ok_or(EnvError::MissingGame)?
            .dispatch(command)?;
        self.steps = self.steps.saturating_add(1);

        let outcome = self
            .game
            .as_ref()
            .ok_or(EnvError::MissingGame)?
            .state()
            .outcome;
        let terminated = outcome.is_some();
        self.truncated =
            !terminated && self.env_config.max_steps > 0 && self.steps >= self.env_config.max_steps;
        let rewards = rewards(outcome);
        if !terminated && !self.truncated {
            self.refresh_decision()?;
        }
        Ok(Transition {
            rewards,
            terminated,
            truncated: self.truncated,
            outcome,
            next: self.decision().cloned(),
        })
    }

    /// Operator-only: the true face of each entry of the current
    /// observation's `hidden` list, in order. A policy must never be given
    /// this as input; it exists so that training can teach a model to guess
    /// these cards from what it does see.
    pub fn hidden_faces(&self) -> Result<Vec<String>, EnvError> {
        let cached = self.current.as_ref().ok_or(EnvError::EpisodeEnded)?;
        let state = self.game.as_ref().ok_or(EnvError::MissingGame)?.state();
        cached
            .hidden
            .iter()
            .map(|id| {
                let entity = state.entity(*id).ok_or(EnvError::HiddenActionEntity(*id))?;
                Ok(entity.card_id.clone())
            })
            .collect()
    }

    pub fn steps(&self) -> usize {
        self.steps
    }

    pub fn pack_hash(&self) -> Result<&str, EnvError> {
        Ok(self
            .game
            .as_ref()
            .ok_or(EnvError::MissingGame)?
            .runtime()
            .pack_hash())
    }

    pub fn card_ids(&self) -> Result<Vec<String>, EnvError> {
        Ok(self
            .game
            .as_ref()
            .ok_or(EnvError::MissingGame)?
            .runtime()
            .card_ids())
    }

    pub fn card_catalog(&self) -> Result<Vec<CardCatalogEntry>, EnvError> {
        Ok(self
            .game
            .as_ref()
            .ok_or(EnvError::MissingGame)?
            .runtime()
            .scripted_definitions()
            .map(|(definition, lua_path, lua_source)| CardCatalogEntry {
                definition: definition.clone(),
                lua_path: lua_path.to_owned(),
                lua_source: lua_source.to_owned(),
            })
            .collect())
    }

    /// Operator-only reproducibility output. Policies receive `Decision`, not
    /// the environment itself, so authoritative replay data stays out of their
    /// observation boundary.
    pub fn replay(&self) -> Result<Replay, EnvError> {
        Ok(self.game.as_ref().ok_or(EnvError::MissingGame)?.replay())
    }

    fn refresh_decision(&mut self) -> Result<(), EnvError> {
        let (actor, view, places, legal) = {
            let game = self.game.as_ref().ok_or(EnvError::MissingGame)?;
            if game.state().outcome.is_some() || self.truncated {
                self.current = None;
                return Ok(());
            }
            let actor = game.state().input_player();
            (
                actor,
                game.state().player_view(actor),
                hidden_places(game.state(), actor),
                game.legal_action_options()?,
            )
        };
        let memory = &mut self.viewers[actor.index()];
        memory.sync(&view)?;
        let (observation, hidden) =
            build_observation(&view, &places, memory, self.env_config.history_limit)?;
        let actions = legal
            .iter()
            .enumerate()
            .map(|(index, action)| encode_action(index, action, &memory.refs, &view))
            .collect::<Result<Vec<_>, _>>()?;
        let commands = legal.into_iter().map(|action| action.command).collect();
        let id = self.next_decision_id;
        self.next_decision_id = self.next_decision_id.wrapping_add(1).max(1);
        self.current = Some(CachedDecision {
            public: Decision {
                id,
                actor_seat: actor.0,
                observation,
                actions,
            },
            commands,
            hidden,
        });
        Ok(())
    }
}

fn build_game(
    runtime: Rc<LuaCardRuntime>,
    config: &MatchConfig,
    seed: u64,
) -> Result<Game<Rc<LuaCardRuntime>>, GameError> {
    let decks = config.decks.clone();
    if config.unrestricted {
        Game::new_unrestricted_with_hero_powers_and_classes(
            runtime,
            decks[0].clone(),
            decks[1].clone(),
            seed,
            config.hero_powers.clone(),
            config.classes.clone(),
        )
    } else {
        Game::new_with_hero_powers_and_classes(
            runtime,
            decks[0].clone(),
            decks[1].clone(),
            seed,
            config.hero_powers.clone(),
            config.classes.clone(),
        )
    }
}

fn rewards(outcome: Option<GameOutcome>) -> [f32; 2] {
    match outcome {
        Some(GameOutcome::Winner(player)) if player == PlayerId::ONE => [1.0, -1.0],
        Some(GameOutcome::Winner(_)) => [-1.0, 1.0],
        Some(GameOutcome::Draw) | None => [0.0, 0.0],
    }
}

#[cfg(test)]
mod tests {
    use std::path::PathBuf;

    use hearth_core::{PublicEvent, Zone};

    use super::*;
    use crate::config::{default_classes, default_hero_powers};

    fn data_path() -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../data")
    }

    fn repeated(card: &str) -> Vec<String> {
        std::iter::repeat_n(card.to_owned(), 20).collect()
    }

    fn config(one: &str, two: &str) -> MatchConfig {
        MatchConfig {
            decks: [repeated(one), repeated(two)],
            hero_powers: default_hero_powers(),
            classes: default_classes(),
            unrestricted: true,
        }
    }

    fn mixed_config(opponent: Vec<String>) -> MatchConfig {
        MatchConfig {
            decks: [repeated("CS2_120"), opponent],
            hero_powers: default_hero_powers(),
            classes: default_classes(),
            unrestricted: true,
        }
    }

    fn action_index(decision: &Decision, kind: ActionKind) -> usize {
        decision
            .actions
            .iter()
            .position(|action| {
                action.kind == kind && (kind != ActionKind::Mulligan || action.sources.is_empty())
            })
            .unwrap()
    }

    #[test]
    fn observation_and_actions_contain_no_authoritative_entity_ids() {
        let environment =
            HearthEnv::load(data_path(), config("CS2_120", "CFM_800"), 7, 100).unwrap();
        let decision = environment.decision().unwrap();
        let json = serde_json::to_value(decision).unwrap();
        assert!(json.get("observation").is_some());
        assert!(json.pointer("/observation/entities").is_some());
        assert!(json.to_string().find("rng_seed").is_none());
        assert!(json.to_string().find("random_counter").is_none());
        assert!(json.to_string().find("command").is_none());
        assert!(json.to_string().find("sequence").is_none());
        assert_eq!(
            decision.observation.schema_version,
            OBSERVATION_SCHEMA_VERSION
        );
    }

    #[test]
    fn entity_references_are_stable_for_the_whole_episode() {
        let mut environment =
            HearthEnv::load(data_path(), config("CS2_120", "CS2_120"), 11, 100).unwrap();
        let first = environment.decision().unwrap().clone();
        let hero = first.observation.self_player.hero;
        let opening_hand = first.observation.self_player.hand.clone();
        assert!(!opening_hand.is_empty());
        assert!(first.observation.history.events.iter().any(|record| {
            record.event.kind == EventKind::CardDrawn
                && record.event.player == Some(RelativePlayer::SelfPlayer)
                && record.event.entities.iter().any(|entity| {
                    entity.role == EventEntityRole::Card && opening_hand.contains(&entity.entity)
                })
        }));

        let keep = action_index(&first, ActionKind::Mulligan);
        let second = environment.step(first.id, keep).unwrap().next.unwrap();
        let keep = action_index(&second, ActionKind::Mulligan);
        let third = environment.step(second.id, keep).unwrap().next.unwrap();

        assert_eq!(third.observation.self_player.hero, hero);
        assert!(
            opening_hand
                .iter()
                .all(|entity| third.observation.self_player.hand.contains(entity))
        );
        let cursors = third
            .observation
            .history
            .events
            .iter()
            .map(|record| record.cursor)
            .collect::<Vec<_>>();
        assert!(cursors.windows(2).all(|pair| pair[0] + 1 == pair[1]));
    }

    #[test]
    fn history_window_has_explicit_cursors() {
        let environment = HearthEnv::load_configured(
            data_path(),
            config("CS2_120", "CS2_120"),
            5,
            EnvConfig {
                max_steps: 100,
                history_limit: Some(2),
            },
        )
        .unwrap();
        let history = &environment.decision().unwrap().observation.history;
        assert_eq!(history.events.len(), 2);
        assert!(history.has_earlier_events);
        assert_eq!(
            history.start_cursor + history.events.len() as u64,
            history.next_cursor
        );
        assert_eq!(history.events.first().unwrap().cursor, history.start_cursor);
        assert!(history.next_cursor > 2);
    }

    #[test]
    fn views_are_identical_when_only_opponent_hidden_cards_change() {
        let hidden_a = ["CFM_800", "CS2_029"]
            .into_iter()
            .cycle()
            .take(20)
            .map(str::to_owned)
            .collect();
        let hidden_b = ["CS2_029", "CFM_800"]
            .into_iter()
            .cycle()
            .take(20)
            .map(str::to_owned)
            .collect();
        let first = HearthEnv::load(data_path(), mixed_config(hidden_a), 17, 100).unwrap();
        let second = HearthEnv::load(data_path(), mixed_config(hidden_b), 17, 100).unwrap();
        assert_eq!(first.decision(), second.decision());
    }

    /// Keeps both opening hands, then ends `turns` turns.
    fn pass_turns(environment: &mut HearthEnv, turns: usize) -> Decision {
        for kind in std::iter::repeat_n(ActionKind::Mulligan, 2)
            .chain(std::iter::repeat_n(ActionKind::EndTurn, turns))
        {
            let decision = environment.decision().unwrap().clone();
            let index = action_index(&decision, kind);
            environment.step(decision.id, index).unwrap();
        }
        environment.decision().unwrap().clone()
    }

    fn end_turn(environment: &mut HearthEnv) -> Decision {
        let decision = environment.decision().unwrap().clone();
        let index = action_index(&decision, ActionKind::EndTurn);
        environment.step(decision.id, index).unwrap().next.unwrap()
    }

    #[test]
    fn a_fork_plays_on_without_touching_the_original() {
        let deck: Vec<String> = ["CS2_120", "CS2_182"]
            .iter()
            .cycle()
            .take(20)
            .map(|card| (*card).to_owned())
            .collect();
        let match_config = MatchConfig {
            decks: [deck.clone(), deck],
            hero_powers: default_hero_powers(),
            classes: default_classes(),
            unrestricted: true,
        };
        let mut environment = HearthEnv::load(data_path(), match_config, 3, 100).unwrap();
        let before = pass_turns(&mut environment, 0);

        // Two turns each: both players draw twice from their reshuffled decks.
        let mut futures = Vec::new();
        for seed in 0..8 {
            let mut fork = environment.fork(seed, &[]).unwrap();
            let mut twin = environment.fork(seed, &[]).unwrap();
            assert_eq!(fork.decision(), Some(&before));
            let mut last = before.clone();
            for _ in 0..4 {
                last = end_turn(&mut fork);
                assert_eq!(
                    last,
                    end_turn(&mut twin),
                    "a fork is determined by its seed"
                );
            }
            futures.push(serde_json::to_string(&last.observation).unwrap());
        }
        assert!(
            futures.iter().any(|future| future != &futures[0]),
            "forks with different seeds draw in different orders"
        );

        // The original is where it was and continues on its own stream.
        assert_eq!(environment.decision(), Some(&before));
        assert_eq!(environment.steps(), 2);
        end_turn(&mut environment);
    }

    fn card_ids(
        game: &Game<Rc<LuaCardRuntime>>,
        cards: impl IntoIterator<Item = EntityId>,
    ) -> Vec<String> {
        let mut ids: Vec<String> = cards
            .into_iter()
            .map(|card| game.state().entities[&card].card_id.clone())
            .collect();
        ids.sort();
        ids
    }

    #[test]
    fn a_fork_deals_the_opponents_hand_again() {
        let deck: Vec<String> = [
            "CS2_120", "CS2_182", "CS2_124", "CS2_119", "CS2_125", "CS2_168", "CS2_172", "CS2_200",
            "CS2_127", "CS2_121",
        ]
        .iter()
        .cycle()
        .take(20)
        .map(|card| (*card).to_owned())
        .collect();
        let match_config = MatchConfig {
            decks: [deck.clone(), deck],
            hero_powers: default_hero_powers(),
            classes: default_classes(),
            unrestricted: true,
        };
        let mut environment = HearthEnv::load(data_path(), match_config, 3, 100).unwrap();
        let before = pass_turns(&mut environment, 2);
        let game = environment.game.as_ref().unwrap();
        let me = game.state().input_player();
        let (mine, theirs) = (game.state().player(me), game.state().player(me.opponent()));
        let hidden = |game: &Game<Rc<LuaCardRuntime>>| {
            let player = game.state().player(me.opponent());
            card_ids(game, player.hand.iter().chain(&player.deck).copied())
        };

        let mut hands = Vec::new();
        for seed in 0..8 {
            let mut fork = environment.fork(seed, &[]).unwrap();
            assert_eq!(fork.decision(), Some(&before), "what I see is unchanged");
            let copy = fork.game.as_ref().unwrap();
            let (my_copy, their_copy) =
                (copy.state().player(me), copy.state().player(me.opponent()));
            assert_eq!(my_copy.hand, mine.hand);
            assert_eq!(their_copy.hand.len(), theirs.hand.len());
            assert_eq!(hidden(copy), hidden(game), "the same cards, dealt again");
            for (cards, zone) in [
                (&their_copy.hand, Zone::Hand),
                (&Vec::from(their_copy.deck.clone()), Zone::Deck),
            ] {
                assert!(
                    cards
                        .iter()
                        .all(|card| copy.state().entities[card].zone == zone)
                );
            }
            hands.push(card_ids(copy, their_copy.hand.iter().copied()));
            // The opponent can play the hand it was dealt.
            for _ in 0..6 {
                let decision = fork.decision().unwrap().clone();
                let index = decision
                    .actions
                    .iter()
                    .position(|action| {
                        matches!(action.kind, ActionKind::PlayCard | ActionKind::PlayCardAt)
                    })
                    .unwrap_or_else(|| action_index(&decision, ActionKind::EndTurn));
                fork.step(decision.id, index).unwrap();
            }
        }
        assert!(
            hands
                .iter()
                .any(|hand| hand != &card_ids(game, theirs.hand.iter().copied()))
        );
    }

    #[test]
    fn a_fork_hides_which_secret_the_opponent_played() {
        let match_config = MatchConfig {
            decks: [repeated("EX1_287"), repeated("CS2_120")],
            hero_powers: default_hero_powers(),
            classes: default_classes(),
            unrestricted: true,
        };
        let mut environment = HearthEnv::load(data_path(), match_config, 3, 100).unwrap();
        // Counterspell costs three: pass until someone holding it can play it.
        let mut decision = pass_turns(&mut environment, 0);
        let play = loop {
            match decision
                .actions
                .iter()
                .position(|action| action.kind == ActionKind::PlayCard)
            {
                Some(play)
                    if environment.match_config.decks[decision.actor_seat as usize][0]
                        == "EX1_287" =>
                {
                    break play;
                }
                _ => decision = end_turn(&mut environment),
            }
        };
        let owner = environment.game.as_ref().unwrap().state().input_player();
        environment.step(decision.id, play).unwrap();
        let secrets = |environment: &HearthEnv| {
            let game = environment.game.as_ref().unwrap();
            card_ids(game, game.state().player(owner).secrets.iter().copied())
        };
        assert_eq!(secrets(&environment), ["EX1_287"]);

        // Its owner knows it.
        for seed in 0..4 {
            assert_eq!(secrets(&environment.fork(seed, &[]).unwrap()), ["EX1_287"]);
        }
        // The other player sees one Mage Secret of that cost and no more.
        end_turn(&mut environment);
        let mut seen = std::collections::BTreeSet::new();
        for seed in 0..32 {
            let mut fork = environment.fork(seed, &[]).unwrap();
            let guess = secrets(&fork);
            assert_eq!(guess.len(), 1);
            let game = fork.game.as_ref().unwrap();
            let definition = game.runtime().definition(&guess[0]).unwrap();
            assert!(
                definition
                    .keywords
                    .iter()
                    .any(|keyword| keyword == "secret")
            );
            assert!(definition.collectible);
            assert_eq!((definition.class.as_str(), definition.cost), ("mage", 3));
            seen.extend(guess);
            for _ in 0..3 {
                end_turn(&mut fork);
            }
        }
        assert!(seen.len() > 2, "{seen:?}");
        assert_eq!(secrets(&environment), ["EX1_287"]);
    }

    fn cycle_deck() -> Vec<String> {
        [
            "CS2_120", "CS2_182", "CS2_124", "CS2_119", "CS2_125", "CS2_168", "CS2_172", "CS2_200",
            "CS2_127", "CS2_121",
        ]
        .iter()
        .cycle()
        .take(20)
        .map(|card| (*card).to_owned())
        .collect()
    }

    fn hidden_in(decision: &Decision, area: HiddenArea) -> Vec<&HiddenCardObservation> {
        let hidden = decision.observation.hidden.iter();
        hidden.filter(|card| card.area == area).collect()
    }

    fn play_or_end_turn(environment: &mut HearthEnv) -> Decision {
        let decision = environment.decision().unwrap().clone();
        let index = decision
            .actions
            .iter()
            .position(|action| matches!(action.kind, ActionKind::PlayCard | ActionKind::PlayCardAt))
            .unwrap_or_else(|| action_index(&decision, ActionKind::EndTurn));
        environment.step(decision.id, index).unwrap().next.unwrap()
    }

    #[test]
    fn the_opponents_hand_is_listed_place_by_place_and_followed_onto_the_board() {
        let match_config = MatchConfig {
            decks: [cycle_deck(), cycle_deck()],
            hero_powers: default_hero_powers(),
            classes: default_classes(),
            unrestricted: true,
        };
        let mut environment = HearthEnv::load(data_path(), match_config, 3, 100).unwrap();
        let decision = pass_turns(&mut environment, 2);
        let game = environment.game.as_ref().unwrap();
        let me = game.state().input_player();
        let theirs = game.state().player(me.opponent());

        let hand = hidden_in(&decision, HiddenArea::Hand);
        assert_eq!(hand.len(), theirs.hand.len());
        assert_eq!(decision.observation.hidden.len(), hand.len());
        for (position, card) in hand.iter().enumerate() {
            assert_eq!(usize::from(card.position), position);
            assert_eq!(card.controller, RelativePlayer::Opponent);
            assert_eq!(card.card_id, None, "nothing has shown its face");
            assert!(card.since_turn.is_some(), "every card was seen arriving");
            let face_up = decision.observation.entities.iter();
            assert!(face_up.clone().all(|entity| entity.entity != card.entity));
        }
        // The card drawn for the opponent's turn came after the opening deal.
        assert!(hand.iter().any(|card| card.since_turn > Some(0)));
        // Only the player who went second was given the Coin.
        let coins = hand.iter().filter(|card| card.created).count();
        assert_eq!(coins, usize::from(game.state().starting_player == me));

        // Training may read the faces; the observation does not carry them.
        assert_eq!(
            environment.hidden_faces().unwrap(),
            theirs
                .hand
                .iter()
                .map(|card| game.state().entities[card].card_id.clone())
                .collect::<Vec<_>>()
        );
        let json = serde_json::to_string(&decision.observation.hidden).unwrap();
        assert!(!json.contains("CS2_"), "{json}");

        // The opponent plays from that hand. Each card that left it is now a
        // card I can read under the reference it had face down.
        let followed: Vec<EntityRef> = hand.iter().map(|card| card.entity).collect();
        let mut decision = end_turn(&mut environment);
        while decision.actor_seat != me.0 {
            decision = play_or_end_turn(&mut environment);
        }
        let hand = hidden_in(&decision, HiddenArea::Hand);
        let played: Vec<EntityRef> = followed
            .into_iter()
            .filter(|card| hand.iter().all(|held| held.entity != *card))
            .collect();
        assert!(!played.is_empty());
        let events = &decision.observation.history.events;
        let board = &decision.observation.opponent.board;
        for card in &played {
            let mut shown = events.iter().filter(|record| {
                let entities = record.event.entities.iter();
                entities.clone().any(|entity| entity.entity == *card)
            });
            assert!(shown.clone().next().is_some());
            let minion = shown.any(|record| record.event.kind == EventKind::MinionPlayed);
            assert_eq!(board.contains(card), minion);
        }
    }

    #[test]
    fn a_shuffle_ends_what_was_known_about_the_cards_in_a_deck() {
        let match_config = MatchConfig {
            decks: [cycle_deck(), cycle_deck()],
            hero_powers: default_hero_powers(),
            classes: default_classes(),
            unrestricted: true,
        };
        let mut environment = HearthEnv::load(data_path(), match_config, 3, 100).unwrap();
        let first = environment.decision().unwrap().clone();
        let me = PlayerId(first.actor_seat);
        let replace = first
            .actions
            .iter()
            .position(|action| action.kind == ActionKind::Mulligan && !action.sources.is_empty())
            .unwrap();
        let sent_back = first.actions[replace].sources.clone();
        let state = |environment: &HearthEnv| environment.game.as_ref().unwrap().state().clone();
        let before = state(&environment).player(me).hand.clone();
        environment.step(first.id, replace).unwrap();
        let after = state(&environment);
        let returned: Vec<EntityId> = before
            .iter()
            .copied()
            .filter(|card| !after.player(me).hand.contains(card))
            .collect();
        assert_eq!(returned.len(), sent_back.len());

        // Both players are told that the whole deck has been lost track of.
        for viewer in [me, me.opponent()] {
            let lost = after
                .public_history(viewer)
                .iter()
                .rev()
                .find_map(|record| match &record.event {
                    PublicEvent::LostTrack { cards } => Some(cards.clone()),
                    _ => None,
                });
            let mut lost = lost.unwrap();
            lost.sort();
            let mut deck: Vec<EntityId> = after.player(me).deck.iter().copied().collect();
            deck.sort();
            assert_eq!(lost, deck);
        }

        // I saw the faces of the cards I sent back, and no longer know where
        // they are: when one is drawn again it is a new card to me.
        let mut decision = environment.decision().unwrap().clone();
        while decision.actor_seat != me.0 {
            let keep = action_index(&decision, ActionKind::Mulligan);
            decision = environment.step(decision.id, keep).unwrap().next.unwrap();
        }
        let memory = &environment.viewers[me.index()];
        for card in &returned {
            assert!(memory.refs.get(*card).is_err());
            assert!(!memory.cards.contains_key(card));
        }
        for _ in 0..30 {
            assert!(hidden_in(&decision, HiddenArea::Deck).is_empty());
            let hand = &decision.observation.self_player.hand;
            assert!(hand.iter().all(|card| !sent_back.contains(card)));
            decision = end_turn(&mut environment);
        }
    }

    #[test]
    fn a_fork_keeps_a_face_the_player_followed_and_deals_the_rest() {
        // Sap returns an enemy minion to its owner's hand.
        let match_config = MatchConfig {
            decks: [repeated("EX1_581"), cycle_deck()],
            hero_powers: default_hero_powers(),
            classes: default_classes(),
            unrestricted: true,
        };
        let mut environment = HearthEnv::load(data_path(), match_config, 3, 100).unwrap();
        let mut decision = pass_turns(&mut environment, 0);
        let me = PlayerId::ONE;
        let sapped = loop {
            let sap = decision.actions.iter().position(|action| {
                decision.actor_seat == me.0
                    && action.kind == ActionKind::PlayCard
                    && action.target.is_some()
            });
            match sap {
                Some(sap) => {
                    let target = decision.actions[sap].target.unwrap();
                    decision = environment.step(decision.id, sap).unwrap().next.unwrap();
                    break target;
                }
                None if decision.actor_seat == me.0 => decision = end_turn(&mut environment),
                None => decision = play_or_end_turn(&mut environment),
            }
        };
        assert_eq!(decision.actor_seat, me.0);

        // The minion is face down again, in the place it went to, and I
        // still know what it is.
        let hand = hidden_in(&decision, HiddenArea::Hand);
        let returned = hand.iter().find(|card| card.entity == sapped).unwrap();
        let face = returned.card_id.clone().unwrap();
        assert_eq!(returned.since_turn, Some(decision.observation.turn));
        assert_eq!(usize::from(returned.position), hand.len() - 1);
        assert_eq!(hand.iter().filter(|card| card.card_id.is_some()).count(), 1);

        let game = environment.game.as_ref().unwrap();
        let theirs = game.state().player(me.opponent());
        let place = theirs.hand[usize::from(returned.position)];
        assert_eq!(game.state().entities[&place].card_id, face);
        let faces = |game: &Game<Rc<LuaCardRuntime>>| -> Vec<String> {
            let hand = game.state().player(me.opponent()).hand.iter();
            hand.map(|card| game.state().entities[card].card_id.clone())
                .collect()
        };
        let mut hands = std::collections::BTreeSet::new();
        for seed in 0..16 {
            let fork = environment.fork(seed, &[]).unwrap();
            let copy = fork.game.as_ref().unwrap();
            assert_eq!(copy.state().player(me.opponent()).hand, theirs.hand);
            assert_eq!(copy.state().entities[&place].card_id, face);
            hands.insert(faces(copy));
        }
        assert!(hands.len() > 1, "the cards I never saw are dealt again");
    }

    #[test]
    fn a_fork_puts_a_guessed_card_in_the_place_it_was_guessed_for() {
        let match_config = MatchConfig {
            decks: [cycle_deck(), cycle_deck()],
            hero_powers: default_hero_powers(),
            classes: default_classes(),
            unrestricted: true,
        };
        let mut environment = HearthEnv::load(data_path(), match_config, 3, 100).unwrap();
        let decision = pass_turns(&mut environment, 2);
        let game = environment.game.as_ref().unwrap();
        let me = game.state().input_player();
        let theirs = game.state().player(me.opponent());
        let pool = |game: &Game<Rc<LuaCardRuntime>>| {
            let player = game.state().player(me.opponent());
            card_ids(game, player.hand.iter().chain(&player.deck).copied())
        };
        let hand = hidden_in(&decision, HiddenArea::Hand);
        let stranger = EntityRef(u16::MAX);

        // A card that is among the opponent's remaining cards is moved, not
        // added; one that is not among them is made.
        for (guess, from_their_cards) in [("CS2_182", true), ("EX1_287", false)] {
            assert_eq!(pool(game).contains(&guess.to_owned()), from_their_cards);
            for seed in 0..8 {
                let guesses = [
                    (hand[1].entity, guess.to_owned()),
                    (stranger, "CS2_120".to_owned()),
                ];
                let fork = environment.fork(seed, &guesses).unwrap();
                let copy = fork.game.as_ref().unwrap();
                let their_copy = copy.state().player(me.opponent());
                assert_eq!(their_copy.hand, theirs.hand);
                assert_eq!(their_copy.deck, theirs.deck);
                assert_eq!(copy.state().entities[&theirs.hand[1]].card_id, guess);
                assert_eq!(pool(copy) == pool(game), from_their_cards);
                let mut fork = fork;
                for _ in 0..6 {
                    play_or_end_turn(&mut fork);
                }
            }
        }
    }

    #[test]
    fn action_indices_are_scoped_to_one_decision() {
        let mut environment =
            HearthEnv::load(data_path(), config("CS2_120", "CS2_120"), 1, 100).unwrap();
        let first = environment.decision().unwrap().clone();
        environment.step(first.id, 0).unwrap();
        let second = environment.decision().unwrap().clone();
        assert_ne!(first.id, second.id);
        assert!(matches!(
            environment.step(first.id, 0),
            Err(EnvError::StaleDecision { .. })
        ));
        assert_eq!(environment.decision().unwrap().id, second.id);
    }

    #[test]
    fn reset_reuses_runtime_and_starts_a_fresh_episode() {
        let match_config = config("CS2_120", "CS2_120");
        let mut environment = HearthEnv::load(data_path(), match_config.clone(), 1, 100).unwrap();
        let pack_hash = environment.pack_hash().unwrap().to_owned();
        let first_id = environment.decision().unwrap().id;
        environment.step(first_id, 0).unwrap();
        let reset = environment.reset(99).unwrap().clone();
        assert_eq!(environment.steps(), 0);
        assert_eq!(environment.pack_hash().unwrap(), pack_hash);
        assert_eq!(reset.actor_seat, PlayerId::ONE.0);
        assert_eq!(reset.observation.phase, DecisionPhase::Mulligan);
        let fresh = HearthEnv::load(data_path(), match_config, 99, 100).unwrap();
        assert_eq!(reset.observation, fresh.decision().unwrap().observation);
        assert_eq!(reset.actions, fresh.decision().unwrap().actions);
    }

    #[test]
    fn reset_match_reuses_runtime_with_different_decks() {
        let mut environment =
            HearthEnv::load(data_path(), config("CS2_120", "CS2_120"), 1, 100).unwrap();
        let pack_hash = environment.pack_hash().unwrap().to_owned();
        let replacement = config("CFM_800", "CFM_800");
        let reset = environment
            .reset_match(replacement.clone(), 2)
            .unwrap()
            .clone();
        assert_eq!(environment.pack_hash().unwrap(), pack_hash);
        let fresh = HearthEnv::load(data_path(), replacement, 2, 100).unwrap();
        assert_eq!(reset.observation, fresh.decision().unwrap().observation);
        assert_eq!(reset.actions, fresh.decision().unwrap().actions);
    }

    #[test]
    fn training_catalog_keeps_definition_and_portable_lua_source_together() {
        let environment =
            HearthEnv::load(data_path(), config("CS2_120", "CS2_120"), 1, 100).unwrap();
        let catalog = environment.card_catalog().unwrap();
        let river_crocolisk = catalog
            .iter()
            .find(|entry| entry.definition.id == "CS2_120")
            .unwrap();
        assert_eq!(river_crocolisk.definition.name, "River Crocolisk");
        assert!(river_crocolisk.lua_path.ends_with("river_crocolisk.lua"));
        assert!(river_crocolisk.lua_source.contains("CS2_120"));
    }

    #[test]
    fn concede_returns_zero_sum_terminal_rewards() {
        let mut environment =
            HearthEnv::load(data_path(), config("CS2_120", "CS2_120"), 1, 100).unwrap();
        let decision = environment.decision().unwrap().clone();
        let concede = decision
            .actions
            .iter()
            .position(|action| action.kind == ActionKind::Concede)
            .unwrap();
        let transition = environment.step(decision.id, concede).unwrap();
        assert!(transition.terminated);
        assert!(!transition.truncated);
        assert_eq!(transition.rewards, [-1.0, 1.0]);
        assert!(transition.next.is_none());
    }

    #[test]
    fn step_limit_is_adapter_truncation_not_a_game_outcome() {
        let mut environment =
            HearthEnv::load(data_path(), config("CS2_120", "CS2_120"), 1, 1).unwrap();
        let decision = environment.decision().unwrap().clone();
        let keep = decision
            .actions
            .iter()
            .position(|action| action.kind == ActionKind::Mulligan && action.sources.is_empty())
            .unwrap();
        let transition = environment.step(decision.id, keep).unwrap();
        assert!(!transition.terminated);
        assert!(transition.truncated);
        assert_eq!(transition.outcome, None);
        assert_eq!(transition.rewards, [0.0, 0.0]);
        assert!(transition.next.is_none());
    }

    #[test]
    fn legal_action_encoding_survives_long_random_walks() {
        for seed in 0_u64..4 {
            let mut environment =
                HearthEnv::load(data_path(), config("CS2_120", "CS2_120"), seed, 200).unwrap();
            for step in 0_usize..200 {
                let Some(decision) = environment.decision().cloned() else {
                    break;
                };
                assert!(!decision.actions.is_empty());
                assert!(
                    decision
                        .actions
                        .iter()
                        .enumerate()
                        .all(|(index, action)| action.index as usize == index)
                );
                let candidates = decision
                    .actions
                    .iter()
                    .enumerate()
                    .filter(|(_, action)| action.kind != ActionKind::Concede)
                    .map(|(index, _)| index)
                    .collect::<Vec<_>>();
                let action = candidates[(seed as usize * 37 + step * 17) % candidates.len()];
                let transition = environment.step(decision.id, action).unwrap();
                if transition.terminated || transition.truncated {
                    break;
                }
            }
        }
    }

    #[test]
    fn aggregate_histories_are_derived_from_the_public_event_stream() {
        let mut environment = HearthEnv::load_configured(
            data_path(),
            config("CS2_120", "CS2_120"),
            3,
            EnvConfig {
                max_steps: 100,
                history_limit: Some(1),
            },
        )
        .unwrap();
        for expected in [
            ActionKind::Mulligan,
            ActionKind::Mulligan,
            ActionKind::EndTurn,
            ActionKind::EndTurn,
        ] {
            let decision = environment.decision().unwrap().clone();
            let action = decision
                .actions
                .iter()
                .position(|action| {
                    action.kind == expected
                        && (expected != ActionKind::Mulligan || action.sources.is_empty())
                })
                .unwrap();
            environment.step(decision.id, action).unwrap();
        }
        let decision = environment.decision().unwrap().clone();
        let play = decision
            .actions
            .iter()
            .position(|action| matches!(action.kind, ActionKind::PlayCard | ActionKind::PlayCardAt))
            .unwrap();
        let transition = environment.step(decision.id, play).unwrap();
        let next = transition.next.unwrap();
        assert_eq!(
            next.observation.self_player.history.cards_played,
            ["CS2_120"]
        );
        assert_eq!(
            next.observation.self_player.history.minions_played,
            ["CS2_120"]
        );
        assert_eq!(next.observation.history.events.len(), 1);
        assert!(next.observation.history.has_earlier_events);
        let core_view = environment
            .game
            .as_ref()
            .unwrap()
            .state()
            .player_view(PlayerId::ONE);
        assert!(core_view.history.iter().any(|record| matches!(
            &record.event,
            PublicEvent::MinionPlayed { player, minion }
                if *player == PlayerId::ONE && minion.card_id == "CS2_120"
        )));
    }
}
