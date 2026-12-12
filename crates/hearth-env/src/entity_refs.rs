use std::collections::BTreeMap;

use hearth_core::{EntityId, PublicEntity};

use crate::{EntityRef, EnvError};

/// Episode-local entity identities for one player's observation stream.
/// Authoritative IDs never cross the adapter boundary.
///
/// A reference is handed out the first time the player meets a card, face up
/// or face down, and lasts for as long as the player could keep a finger on
/// that card. `forget` ends it, so the card comes back as a stranger.
#[derive(Clone, Default)]
pub(crate) struct EpisodeRefs {
    by_authoritative: BTreeMap<EntityId, EntityRef>,
    issued: u16,
}

impl EpisodeRefs {
    pub(crate) fn observe(&mut self, entity: EntityId) -> Result<EntityRef, EnvError> {
        if let Some(reference) = self.by_authoritative.get(&entity) {
            return Ok(*reference);
        }
        let reference = EntityRef(self.issued);
        self.issued = self
            .issued
            .checked_add(1)
            .ok_or(EnvError::TooManyObservedEntities)?;
        self.by_authoritative.insert(entity, reference);
        Ok(reference)
    }

    pub(crate) fn forget(&mut self, entity: EntityId) {
        self.by_authoritative.remove(&entity);
    }

    pub(crate) fn observe_public(&mut self, entity: &PublicEntity) -> Result<EntityRef, EnvError> {
        self.observe(entity.id)
    }

    pub(crate) fn get(&self, entity: EntityId) -> Result<EntityRef, EnvError> {
        self.by_authoritative
            .get(&entity)
            .copied()
            .ok_or(EnvError::HiddenActionEntity(entity))
    }
}
