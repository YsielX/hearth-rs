use std::rc::Rc;

use crate::{
    AuraSpec, CardActionSpec, CardDefinition, ChoiceValue, EffectSpec, EntityId, GameState,
    ScriptEvent,
};

/// The stable boundary between the deterministic Rust engine and a card script host.
pub trait CardRuntime {
    fn pack_hash(&self) -> &str;

    fn definition(&self, card_id: &str) -> Option<&CardDefinition>;

    fn card_ids(&self) -> Vec<String>;

    fn keyword_i32_rule(
        &self,
        state: &GameState,
        entity: EntityId,
        rule: &str,
        initial: i32,
        other: Option<EntityId>,
    ) -> Result<i32, String>;

    fn keyword_bool_rule(
        &self,
        state: &GameState,
        entity: EntityId,
        rule: &str,
        initial: bool,
        other: Option<EntityId>,
    ) -> Result<bool, String>;

    fn valid_targets(&self, state: &GameState, source: EntityId) -> Result<Vec<EntityId>, String>;

    fn location_targets(
        &self,
        state: &GameState,
        source: EntityId,
    ) -> Result<Vec<EntityId>, String>;

    fn card_actions(
        &self,
        state: &GameState,
        source: EntityId,
    ) -> Result<Vec<CardActionSpec>, String>;

    fn action_targets(
        &self,
        state: &GameState,
        source: EntityId,
        action: &str,
    ) -> Result<Vec<EntityId>, String>;

    fn on_card_action(
        &self,
        state: &GameState,
        source: EntityId,
        action: &str,
        spent: u8,
        target: Option<EntityId>,
    ) -> Result<Vec<EffectSpec>, String>;

    fn on_play(
        &self,
        state: &GameState,
        source: EntityId,
        target: Option<EntityId>,
    ) -> Result<Vec<EffectSpec>, String>;

    fn on_location_use(
        &self,
        state: &GameState,
        source: EntityId,
        target: Option<EntityId>,
    ) -> Result<Vec<EffectSpec>, String>;

    fn on_event(
        &self,
        state: &GameState,
        listener: EntityId,
        event: &ScriptEvent,
    ) -> Result<Vec<EffectSpec>, String>;

    fn on_resume(
        &self,
        state: &GameState,
        source: EntityId,
        continuation_owner: Option<&str>,
        hook: &str,
        choice: &ChoiceValue,
    ) -> Result<Vec<EffectSpec>, String>;

    fn on_continue(
        &self,
        state: &GameState,
        source: EntityId,
        continuation_owner: Option<&str>,
        hook: &str,
        payload: Option<&ChoiceValue>,
    ) -> Result<Vec<EffectSpec>, String>;

    fn auras(&self, state: &GameState, source: EntityId) -> Result<Vec<AuraSpec>, String>;
}

/// A shared runtime is a runtime. Every hook takes `&self` and the game state
/// is passed in, so several games may run on one script host; this is what
/// lets `Game::fork` copy a game without loading the cards again.
impl<T: CardRuntime + ?Sized> CardRuntime for Rc<T> {
    fn pack_hash(&self) -> &str {
        (**self).pack_hash()
    }

    fn definition(&self, card_id: &str) -> Option<&CardDefinition> {
        (**self).definition(card_id)
    }

    fn card_ids(&self) -> Vec<String> {
        (**self).card_ids()
    }

    fn keyword_i32_rule(
        &self,
        state: &GameState,
        entity: EntityId,
        rule: &str,
        initial: i32,
        other: Option<EntityId>,
    ) -> Result<i32, String> {
        (**self).keyword_i32_rule(state, entity, rule, initial, other)
    }

    fn keyword_bool_rule(
        &self,
        state: &GameState,
        entity: EntityId,
        rule: &str,
        initial: bool,
        other: Option<EntityId>,
    ) -> Result<bool, String> {
        (**self).keyword_bool_rule(state, entity, rule, initial, other)
    }

    fn valid_targets(&self, state: &GameState, source: EntityId) -> Result<Vec<EntityId>, String> {
        (**self).valid_targets(state, source)
    }

    fn location_targets(
        &self,
        state: &GameState,
        source: EntityId,
    ) -> Result<Vec<EntityId>, String> {
        (**self).location_targets(state, source)
    }

    fn card_actions(
        &self,
        state: &GameState,
        source: EntityId,
    ) -> Result<Vec<CardActionSpec>, String> {
        (**self).card_actions(state, source)
    }

    fn action_targets(
        &self,
        state: &GameState,
        source: EntityId,
        action: &str,
    ) -> Result<Vec<EntityId>, String> {
        (**self).action_targets(state, source, action)
    }

    fn on_card_action(
        &self,
        state: &GameState,
        source: EntityId,
        action: &str,
        spent: u8,
        target: Option<EntityId>,
    ) -> Result<Vec<EffectSpec>, String> {
        (**self).on_card_action(state, source, action, spent, target)
    }

    fn on_play(
        &self,
        state: &GameState,
        source: EntityId,
        target: Option<EntityId>,
    ) -> Result<Vec<EffectSpec>, String> {
        (**self).on_play(state, source, target)
    }

    fn on_location_use(
        &self,
        state: &GameState,
        source: EntityId,
        target: Option<EntityId>,
    ) -> Result<Vec<EffectSpec>, String> {
        (**self).on_location_use(state, source, target)
    }

    fn on_event(
        &self,
        state: &GameState,
        listener: EntityId,
        event: &ScriptEvent,
    ) -> Result<Vec<EffectSpec>, String> {
        (**self).on_event(state, listener, event)
    }

    fn on_resume(
        &self,
        state: &GameState,
        source: EntityId,
        continuation_owner: Option<&str>,
        hook: &str,
        choice: &ChoiceValue,
    ) -> Result<Vec<EffectSpec>, String> {
        (**self).on_resume(state, source, continuation_owner, hook, choice)
    }

    fn on_continue(
        &self,
        state: &GameState,
        source: EntityId,
        continuation_owner: Option<&str>,
        hook: &str,
        payload: Option<&ChoiceValue>,
    ) -> Result<Vec<EffectSpec>, String> {
        (**self).on_continue(state, source, continuation_owner, hook, payload)
    }

    fn auras(&self, state: &GameState, source: EntityId) -> Result<Vec<AuraSpec>, String> {
        (**self).auras(state, source)
    }
}
