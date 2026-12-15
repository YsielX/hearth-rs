use super::*;
use crate::CardId;

const GAME_FORMAT_VERSION: u32 = 4;

struct GameSetupOptions {
    hero_powers: [String; 2],
    classes: [String; 2],
    enforce_deck_classes: [bool; 2],
    starting_player: PlayerId,
    sideboards: [BTreeMap<String, Vec<String>>; 2],
}

impl<R: CardRuntime> Game<R> {
    /// Construct a research position on a disposable fork. This is not a
    /// draw event or a player command. The resulting position has no replay.
    /// Each offer consumes an actual remaining copy, including duplicates.
    pub fn with_experimental_offer(
        mut self,
        cards: &[CardId],
        extra_mana: u8,
    ) -> Result<Self, GameError> {
        if self.state.mulligan.is_some()
            || self.state.pending_input.is_some()
            || self.state.outcome.is_some()
        {
            return Err(GameError::InvalidExperiment("requires a main phase"));
        }
        let player = self.state.active_player;
        let p = self.state.player_mut(player);
        if p.hand.len() + cards.len() > MAX_HAND_SIZE || extra_mana > 30 {
            return Err(GameError::InvalidExperiment("hand or mana limit"));
        }
        p.mana = p
            .mana
            .checked_add(extra_mana)
            .ok_or(GameError::InvalidExperiment("mana overflow"))?;
        p.temporary_mana += extra_mana;
        for card in cards {
            let index = self
                .state
                .player(player)
                .deck
                .iter()
                .position(|id| self.state.entities[id].card_id == *card)
                .ok_or(GameError::InvalidExperiment("card absent from deck"))?;
            let id = self.state.player_mut(player).deck.remove(index).unwrap();
            let entity = self.state.entities.get_mut(&id).unwrap();
            entity.zone = Zone::Hand;
            entity.entered_hand_turn = Some(self.state.turn);
            self.state.player_mut(player).hand.push(id);
        }
        self.refresh_auras()?;
        Ok(self)
    }

    pub fn new(
        runtime: R,
        deck_one: Vec<String>,
        deck_two: Vec<String>,
        seed: u64,
    ) -> Result<Self, GameError> {
        Self::new_with_hero_powers(
            runtime,
            deck_one,
            deck_two,
            seed,
            [DEFAULT_HERO_POWER.to_owned(), DEFAULT_HERO_POWER.to_owned()],
        )
    }

    pub fn new_unrestricted(
        runtime: R,
        deck_one: Vec<String>,
        deck_two: Vec<String>,
        seed: u64,
    ) -> Result<Self, GameError> {
        Self::new_unrestricted_with_hero_powers_and_classes(
            runtime,
            deck_one,
            deck_two,
            seed,
            [DEFAULT_HERO_POWER.to_owned(), DEFAULT_HERO_POWER.to_owned()],
            ["mage".to_owned(), "mage".to_owned()],
        )
    }

    pub fn new_with_hero_powers(
        runtime: R,
        deck_one: Vec<String>,
        deck_two: Vec<String>,
        seed: u64,
        hero_powers: [String; 2],
    ) -> Result<Self, GameError> {
        Self::new_with_hero_powers_and_classes(
            runtime,
            deck_one,
            deck_two,
            seed,
            hero_powers,
            ["mage".to_owned(), "mage".to_owned()],
        )
    }

    pub fn new_with_hero_powers_and_classes(
        runtime: R,
        deck_one: Vec<String>,
        deck_two: Vec<String>,
        seed: u64,
        hero_powers: [String; 2],
        classes: [String; 2],
    ) -> Result<Self, GameError> {
        Self::new_with_deck_class_enforcement(
            runtime,
            deck_one,
            deck_two,
            seed,
            GameSetupOptions {
                hero_powers,
                classes,
                enforce_deck_classes: [true, true],
                starting_player: PlayerId::ONE,
                sideboards: Default::default(),
            },
        )
    }

    /// Constructs a normal game with an explicitly selected first player.
    ///
    /// Callers that randomize the opening order must store their result here;
    /// replay and snapshot reconstruction will then reproduce the same order.
    pub fn new_with_hero_powers_classes_and_starting_player(
        runtime: R,
        deck_one: Vec<String>,
        deck_two: Vec<String>,
        seed: u64,
        hero_powers: [String; 2],
        classes: [String; 2],
        starting_player: PlayerId,
    ) -> Result<Self, GameError> {
        Self::new_with_deck_class_enforcement(
            runtime,
            deck_one,
            deck_two,
            seed,
            GameSetupOptions {
                hero_powers,
                classes,
                enforce_deck_classes: [true, true],
                starting_player,
                sideboards: Default::default(),
            },
        )
    }

    /// Constructs a mechanics sandbox whose decks may intentionally mix
    /// classes. Normal games should use the enforcing constructors above.
    pub fn new_unrestricted_with_hero_powers_and_classes(
        runtime: R,
        deck_one: Vec<String>,
        deck_two: Vec<String>,
        seed: u64,
        hero_powers: [String; 2],
        classes: [String; 2],
    ) -> Result<Self, GameError> {
        Self::new_with_deck_class_enforcement(
            runtime,
            deck_one,
            deck_two,
            seed,
            GameSetupOptions {
                hero_powers,
                classes,
                enforce_deck_classes: [false, false],
                starting_player: PlayerId::ONE,
                sideboards: Default::default(),
            },
        )
    }

    /// Constructs an unrestricted mechanics sandbox with an explicitly
    /// selected first player.
    pub fn new_unrestricted_with_hero_powers_classes_and_starting_player(
        runtime: R,
        deck_one: Vec<String>,
        deck_two: Vec<String>,
        seed: u64,
        hero_powers: [String; 2],
        classes: [String; 2],
        starting_player: PlayerId,
    ) -> Result<Self, GameError> {
        Self::new_with_deck_class_enforcement(
            runtime,
            deck_one,
            deck_two,
            seed,
            GameSetupOptions {
                hero_powers,
                classes,
                enforce_deck_classes: [false, false],
                starting_player,
                sideboards: Default::default(),
            },
        )
    }

    /// Constructs a game with external constructed sideboards.
    pub fn new_with_sideboards_hero_powers_classes_and_starting_player(
        runtime: R,
        deck_one: Vec<String>,
        deck_two: Vec<String>,
        sideboards: [BTreeMap<String, Vec<String>>; 2],
        seed: u64,
        hero_powers: [String; 2],
        classes: [String; 2],
        starting_player: PlayerId,
        unrestricted: bool,
    ) -> Result<Self, GameError> {
        Self::new_with_deck_class_enforcement(
            runtime,
            deck_one,
            deck_two,
            seed,
            GameSetupOptions {
                hero_powers,
                classes,
                enforce_deck_classes: [!unrestricted, !unrestricted],
                starting_player,
                sideboards,
            },
        )
    }

    fn new_with_deck_class_enforcement(
        runtime: R,
        deck_one: Vec<String>,
        deck_two: Vec<String>,
        seed: u64,
        options: GameSetupOptions,
    ) -> Result<Self, GameError> {
        let GameSetupOptions {
            hero_powers,
            classes,
            enforce_deck_classes,
            starting_player,
            sideboards,
        } = options;
        if !matches!(starting_player, PlayerId::ONE | PlayerId::TWO) {
            return Err(GameError::InvalidStartingPlayer(starting_player));
        }
        let deck_rules = [deck_one.as_slice(), deck_two.as_slice()].map(|deck| {
            let definitions = deck
                .iter()
                .filter_map(|card_id| runtime.definition(card_id));
            let maximum = definitions
                .clone()
                .filter_map(|definition| definition.deck_size)
                .map(usize::from)
                .max()
                .unwrap_or(30);
            let starting_health = definitions
                .filter_map(|definition| definition.starting_health)
                .max()
                .unwrap_or(30);
            (maximum, starting_health)
        });
        for (player, deck) in [
            (PlayerId::ONE, deck_one.as_slice()),
            (PlayerId::TWO, deck_two.as_slice()),
        ] {
            if deck.is_empty() {
                return Err(GameError::EmptyDeck(player));
            }
            let maximum = deck_rules[player.index()].0;
            if deck.len() > maximum {
                return Err(GameError::DeckTooLarge {
                    player,
                    cards: deck.len(),
                    maximum,
                });
            }
        }
        for player in [PlayerId::ONE, PlayerId::TWO] {
            let class = &classes[player.index()];
            if class.trim().is_empty() || class.len() > 64 {
                return Err(GameError::InvalidPlayerClass {
                    player,
                    class: class.clone(),
                });
            }
        }
        let mut entities = std::collections::BTreeMap::new();
        let hero_one = EntityId(1);
        let hero_two = EntityId(2);
        entities.insert(hero_one, Self::hero(hero_one, PlayerId::ONE, 1));
        entities.insert(hero_two, Self::hero(hero_two, PlayerId::TWO, 2));

        let empty_player = |id, hero, class| PlayerState {
            id,
            class,
            hero,
            deck: VecDeque::new(),
            hand: Vec::new(),
            board: Vec::new(),
            weapon: None,
            hero_power: EntityId(0),
            hero_power_used: false,
            hero_power_uses: 0,
            hero_power_uses_this_turn: 0,
            secrets: Vec::new(),
            graveyard: Vec::new(),
            minions_died_history: Vec::new(),
            discarded_cards_history: Vec::new(),
            discarded_card_ids_history: Vec::new(),
            starting_deck: Vec::new(),
            sideboards: BTreeMap::new(),
            cards_added_to_hand_history: Vec::new(),
            mana: 0,
            max_mana: 0,
            temporary_mana: 0,
            resources: BTreeMap::new(),
            resources_spent: BTreeMap::new(),
            overload_pending: 0,
            overloaded_mana: 0,
            overload_queued_total: 0,
            hero_last_healed_turn: None,
            cards_played_this_turn: 0,
            cards_played_history: Vec::new(),
            cards_played_last_turn: Vec::new(),
            cards_played_current_turn: Vec::new(),
            spells_cast_history: Vec::new(),
            spell_cast_records: Vec::new(),
            minions_played_history: Vec::new(),
            minions_summoned_history: Vec::new(),
            weapons_played_history: Vec::new(),
            weapons_destroyed_history: Vec::new(),
            locations_played_history: Vec::new(),
            fatigue: 0,
            keywords: Vec::new(),
            public_statuses: Vec::new(),
            script_data: Default::default(),
            extra_turns: 0,
        };

        let state = GameState {
            rng_seed: seed,
            random_counter: 0,
            turn: 0,
            starting_player,
            active_player: starting_player,
            players: [
                empty_player(PlayerId::ONE, hero_one, classes[0].clone()),
                empty_player(PlayerId::TWO, hero_two, classes[1].clone()),
            ],
            entities,
            next_entity_id: 3,
            next_timestamp: 3,
            next_enchantment_id: 1,
            next_event_id: 1,
            outcome: None,
            mulligan: None,
            pending_input: None,
            log: Vec::new(),
            public_logs: std::array::from_fn(|_| std::sync::Arc::new(Vec::new())),
        };

        let initial_decks = [deck_one.clone(), deck_two.clone()];
        let initial_sideboards = sideboards.clone();
        let initial_hero_powers = hero_powers.clone();
        let initial_classes = classes;
        let mut game = Self {
            runtime,
            state,
            rng: ChaCha8Rng::seed_from_u64(seed),
            initial_decks,
            initial_sideboards,
            initial_hero_powers,
            initial_classes,
            enforce_deck_classes,
            command_history: Vec::new(),
        };
        for player in [PlayerId::ONE, PlayerId::TWO] {
            let class = game.state.player(player).class.clone();
            let heroes = game
                .runtime
                .card_ids()
                .into_iter()
                .filter_map(|card_id| game.runtime.definition(&card_id))
                .filter(|definition| {
                    definition.starting_hero && definition.class.eq_ignore_ascii_case(&class)
                })
                .cloned()
                .collect::<Vec<_>>();
            if heroes.len() > 1 {
                return Err(GameError::AmbiguousStartingHero(class));
            }
            let Some(definition) = heroes.into_iter().next() else {
                continue;
            };
            if definition.kind != CardKind::Hero {
                return Err(GameError::InvalidHero(definition.id));
            }
            let hero = game.state.player(player).hero;
            let timestamp = game.state.entities[&hero].timestamp;
            game.state.entities.insert(
                hero,
                Self::from_definition(hero, player, Zone::Hero, timestamp, &definition),
            );
        }
        for player in [PlayerId::ONE, PlayerId::TWO] {
            let starting_health = deck_rules[player.index()].1;
            let hero = game.state.player(player).hero;
            let entity = game.state.entities.get_mut(&hero).unwrap();
            entity.base_health = starting_health;
            entity.max_health = starting_health;
            entity.damage = 0;
        }
        for player in [PlayerId::ONE, PlayerId::TWO] {
            let definition = game
                .runtime
                .definition(&hero_powers[player.index()])
                .ok_or_else(|| GameError::UnknownCard(hero_powers[player.index()].clone()))?;
            if definition.kind != CardKind::HeroPower {
                return Err(GameError::InvalidHeroPower(
                    hero_powers[player.index()].clone(),
                ));
            }
            let hero_power =
                game.instantiate(&hero_powers[player.index()], player, Zone::HeroPower)?;
            game.state.player_mut(player).hero_power = hero_power;
        }
        game.install_deck(PlayerId::ONE, deck_one)?;
        game.install_deck(PlayerId::TWO, deck_two)?;
        game.install_sideboards(PlayerId::ONE, sideboards[0].clone())?;
        game.install_sideboards(PlayerId::TWO, sideboards[1].clone())?;

        // Start-of-game cards listen from the deck. Resolve them before the
        // opening hand is drawn, matching Hearthstone's setup ordering.
        let effects = game.publish(GameEvent::GameStarted)?;
        game.resolve_effects(effects)?;

        let second_player = starting_player.opponent();
        game.draw_starting_hand(starting_player, 3)?;
        game.draw_starting_hand(second_player, 4)?;
        game.state.mulligan = Some(crate::MulliganState {
            current_player: starting_player,
            eligible: [
                game.state.player(PlayerId::ONE).hand.clone(),
                game.state.player(PlayerId::TWO).hand.clone(),
            ],
        });
        game.state.validate().map_err(GameError::Invariant)?;
        Ok(game)
    }

    pub fn from_replay(runtime: R, replay: &Replay) -> Result<Self, GameError> {
        if replay.format_version != GAME_FORMAT_VERSION {
            return Err(GameError::ReplayCommandFailed {
                index: 0,
                message: format!("unsupported replay format {}", replay.format_version),
            });
        }
        if runtime.pack_hash() != replay.card_pack_hash {
            return Err(GameError::ReplayPackMismatch {
                replay: replay.card_pack_hash.clone(),
                loaded: runtime.pack_hash().to_owned(),
            });
        }
        let mut game = Self::new_with_deck_class_enforcement(
            runtime,
            replay.decks[0].clone(),
            replay.decks[1].clone(),
            replay.seed,
            GameSetupOptions {
                hero_powers: replay.hero_powers.clone(),
                classes: replay.classes.clone(),
                enforce_deck_classes: replay.enforce_deck_classes,
                starting_player: replay.starting_player,
                sideboards: replay.sideboards.clone(),
            },
        )?;
        for (index, command) in replay.commands.iter().cloned().enumerate() {
            game.dispatch(command)
                .map_err(|error| GameError::ReplayCommandFailed {
                    index,
                    message: error.to_string(),
                })?;
        }
        Ok(game)
    }

    pub fn state(&self) -> &GameState {
        &self.state
    }

    pub fn runtime(&self) -> &R {
        &self.runtime
    }

    /// Consumes the game and returns its rule runtime. Frontends that run many
    /// matches can reuse an expensive runtime without teaching the rules engine
    /// about worker pools, reinforcement learning, or any other caller policy.
    pub fn into_runtime(self) -> R {
        self.runtime
    }

    pub fn replay(&self) -> Replay {
        Replay {
            format_version: GAME_FORMAT_VERSION,
            card_pack_hash: self.runtime.pack_hash().to_owned(),
            seed: self.state.rng_seed,
            starting_player: self.state.starting_player,
            decks: self.initial_decks.clone(),
            sideboards: self.initial_sideboards.clone(),
            hero_powers: self.initial_hero_powers.clone(),
            classes: self.initial_classes.clone(),
            enforce_deck_classes: self.enforce_deck_classes,
            commands: self.command_history.clone(),
        }
    }

    /// Creates a portable checkpoint. The embedded replay is used as a proof when restoring,
    /// so corrupted or hand-edited authoritative state is rejected rather than trusted.
    pub fn snapshot(&self) -> GameSnapshot {
        GameSnapshot {
            format_version: GAME_FORMAT_VERSION,
            replay: self.replay(),
            state: self.state.clone(),
        }
    }

    pub fn from_snapshot(runtime: R, snapshot: &GameSnapshot) -> Result<Self, GameError> {
        if snapshot.format_version != GAME_FORMAT_VERSION {
            return Err(GameError::UnsupportedSnapshot(snapshot.format_version));
        }
        let game = Self::from_replay(runtime, &snapshot.replay)?;
        let mut expected = snapshot.state.clone();
        // Public logs are a replay-derived observer cache and are deliberately
        // omitted from serialized snapshots. Never trust them as proof of the
        // authoritative state.
        expected.public_logs = game.state.public_logs.clone();
        if game.state != expected {
            return Err(GameError::SnapshotStateMismatch);
        }
        Ok(game)
    }
}

impl<R: CardRuntime + Clone> Game<R> {
    /// An independent copy of this game for `viewer` to think ahead in.
    ///
    /// The copy continues from the same position, but every card `viewer`
    /// cannot read is dealt again from `seed`:
    ///
    /// * the random stream is reseeded;
    /// * the faces of the opponent's hand and deck are dealt again among
    ///   those places, and so are the faces of the viewer's own deck;
    /// * each of the opponent's Secrets becomes a random Secret of the same
    ///   class and cost, which is what a hidden Secret shows.
    ///
    /// Only faces move. Every place keeps its entity ID, so whatever `viewer`
    /// has followed about a place, such as the turn its card was drawn, still
    /// describes that place in the copy.
    ///
    /// `known` names the face `viewer` knows or supposes to lie behind an ID.
    /// Where the card really is that one it stays put. Where it is not, the
    /// face is taken from that player's other dealt cards, or made new when
    /// none of them has it. The caller decides what is knowledge and what is
    /// a guess; an ID that is not face down for `viewer` is ignored.
    ///
    /// A line played in a fork is therefore one possible game, not this one.
    /// Without `known` the copy forgets everything `viewer` had worked out,
    /// and it deals the opponent's cards from their real remaining cards.
    ///
    /// A fork is not a recording. Its `replay` and `snapshot` still describe
    /// the game it was copied from and do not reproduce the fork.
    pub fn fork(
        &self,
        seed: u64,
        viewer: PlayerId,
        known: &BTreeMap<EntityId, CardId>,
    ) -> Result<Self, GameError> {
        let mut fork = Self {
            runtime: self.runtime.clone(),
            state: self.state.clone(),
            rng: ChaCha8Rng::seed_from_u64(seed),
            initial_decks: self.initial_decks.clone(),
            initial_sideboards: self.initial_sideboards.clone(),
            initial_hero_powers: self.initial_hero_powers.clone(),
            initial_classes: self.initial_classes.clone(),
            enforce_deck_classes: self.enforce_deck_classes,
            command_history: self.command_history.clone(),
        };
        // A card that an open choice shows or acts on stays as it is.
        let mut shown = Vec::new();
        if let Some(pending) = &fork.state.pending_input {
            shown.push(pending.source);
            for option in &pending.options {
                option.value.entities(&mut shown);
            }
        }
        let opponent = viewer.opponent();
        let own_deck = fork.state.player(viewer).deck.iter().copied().collect();
        fork.deal_faces(viewer, own_deck, known, &shown)?;
        let theirs = fork.state.player(opponent);
        let their_cards = theirs.hand.iter().chain(&theirs.deck).copied().collect();
        fork.deal_faces(opponent, their_cards, known, &shown)?;
        fork.deal_secrets(opponent, known, &shown)?;
        fork.refresh_auras()?;
        Ok(fork)
    }

    /// Puts `face` where `place` is. The place keeps what a viewer can follow
    /// without reading the card: its ID, its zone and how long it has been
    /// there.
    fn set_face(&mut self, place: EntityId, face: Entity) {
        let entity = self.state.entities.get_mut(&place).unwrap();
        *entity = Entity {
            id: entity.id,
            zone: entity.zone,
            timestamp: entity.timestamp,
            entered_hand_turn: entity.entered_hand_turn,
            ..face
        };
    }

    /// A face that is in no zone, for `set_face` to put somewhere.
    fn new_face(&mut self, card: &str, player: PlayerId) -> Result<Entity, GameError> {
        let made = self.instantiate(card, player, Zone::Removed)?;
        Ok(self.state.entities[&made].clone())
    }

    fn deal_faces(
        &mut self,
        player: PlayerId,
        places: Vec<EntityId>,
        known: &BTreeMap<EntityId, CardId>,
        shown: &[EntityId],
    ) -> Result<(), GameError> {
        let open: Vec<EntityId> = places
            .into_iter()
            .filter(|place| {
                !shown.contains(place)
                    && known.get(place) != Some(&self.state.entities[place].card_id)
            })
            .collect();
        let mut faces: Vec<Entity> = open
            .iter()
            .map(|place| self.state.entities[place].clone())
            .collect();
        faces.shuffle(&mut self.rng);
        // Supposed faces first, so that each finds its card before the rest
        // are dealt out.
        let mut dealt = Vec::with_capacity(open.len());
        for place in open.iter().filter(|place| known.contains_key(place)) {
            let card = &known[place];
            let face = match faces.iter().position(|face| &face.card_id == card) {
                Some(index) => faces.swap_remove(index),
                None => self.new_face(card, player)?,
            };
            dealt.push((*place, face));
        }
        // A face made new leaves one of the old ones undealt.
        for place in open.iter().filter(|place| !known.contains_key(place)) {
            dealt.push((*place, faces.pop().unwrap()));
        }
        for (place, face) in dealt {
            self.set_face(place, face);
        }
        Ok(())
    }

    fn deal_secrets(
        &mut self,
        player: PlayerId,
        known: &BTreeMap<EntityId, CardId>,
        shown: &[EntityId],
    ) -> Result<(), GameError> {
        let is_secret = |definition: &CardDefinition| {
            definition.secret
                || definition
                    .keywords
                    .iter()
                    .any(|keyword| keyword == "secret")
        };
        for place in self.state.player(player).secrets.clone() {
            let entity = &self.state.entities[&place];
            let definition = self.runtime.definition(&entity.card_id);
            let Some(definition) = definition.filter(|definition| is_secret(definition)) else {
                continue;
            };
            // Quests and the like lie face up.
            if entity.is_public_objective() || shown.contains(&place) {
                continue;
            }
            let card = match known.get(&place) {
                Some(card) => card.clone(),
                None => {
                    // Two copies of one Secret cannot be in play together.
                    let others: Vec<&String> = self
                        .state
                        .player(player)
                        .secrets
                        .iter()
                        .filter(|&&other| other != place)
                        .map(|other| &self.state.entities[other].card_id)
                        .collect();
                    let mut candidates: Vec<String> = self
                        .runtime
                        .card_ids()
                        .into_iter()
                        .filter(|card| !others.contains(&card))
                        .filter(|card| {
                            self.runtime.definition(card).is_some_and(|other| {
                                is_secret(other)
                                    && other.collectible
                                    && other.class == definition.class
                                    && other.cost == definition.cost
                            })
                        })
                        .collect();
                    candidates.sort_unstable();
                    if candidates.is_empty() {
                        continue;
                    }
                    candidates.swap_remove(self.rng.random_range(0..candidates.len()))
                }
            };
            if card != self.state.entities[&place].card_id {
                let face = self.new_face(&card, player)?;
                self.set_face(place, face);
            }
        }
        Ok(())
    }
}
