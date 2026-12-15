use hearth_env::{EnvConfig, HearthEnv as RustHearthEnv, MatchConfig};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;

fn runtime_error(error: impl ToString) -> PyErr {
    PyRuntimeError::new_err(error.to_string())
}

fn to_json(value: &impl serde::Serialize) -> PyResult<String> {
    serde_json::to_string(value).map_err(runtime_error)
}

/// Thin Python transport for the framework-neutral Rust adapter.
///
/// JSON keeps the ABI stable and inspectable during environment development.
/// The training layer can later replace this transport with NumPy buffers
/// without changing `hearth-env` or the game engine.
#[pyclass(unsendable, name = "HearthEnv")]
struct PyHearthEnv {
    inner: RustHearthEnv,
}

#[pymethods]
impl PyHearthEnv {
    #[new]
    #[pyo3(signature = (data_path, match_config_json, seed=0, max_steps=1000, history_limit=None))]
    fn new(
        data_path: &str,
        match_config_json: &str,
        seed: u64,
        max_steps: usize,
        history_limit: Option<usize>,
    ) -> PyResult<Self> {
        let match_config: MatchConfig = serde_json::from_str(match_config_json)
            .map_err(|error| PyValueError::new_err(error.to_string()))?;
        let inner = RustHearthEnv::load_configured(
            data_path,
            match_config,
            seed,
            EnvConfig {
                max_steps,
                history_limit,
            },
        )
        .map_err(runtime_error)?;
        Ok(Self { inner })
    }

    fn decision_json(&self) -> PyResult<Option<String>> {
        self.inner.decision().map(to_json).transpose()
    }

    fn heuristic_action(&self, decision_id: u64) -> PyResult<usize> {
        self.inner
            .heuristic_action(decision_id)
            .map_err(runtime_error)
    }

    fn teacher_request_json(
        &self,
        decision_id: u64,
        known_choices_json: &str,
        allow_concede: bool,
    ) -> PyResult<String> {
        let memory = serde_json::from_str(known_choices_json).map_err(runtime_error)?;
        to_json(
            &self
                .inner
                .teacher_request(decision_id, memory, allow_concede)
                .map_err(runtime_error)?,
        )
    }

    fn reset_json(&mut self, seed: u64) -> PyResult<String> {
        let decision = self.inner.reset(seed).map_err(runtime_error)?;
        to_json(decision)
    }

    fn reset_match_json(&mut self, match_config_json: &str, seed: u64) -> PyResult<String> {
        let match_config: MatchConfig = serde_json::from_str(match_config_json)
            .map_err(|error| PyValueError::new_err(error.to_string()))?;
        let decision = self
            .inner
            .reset_match(match_config, seed)
            .map_err(runtime_error)?;
        to_json(decision)
    }

    fn step_json(&mut self, decision_id: u64, action_index: usize) -> PyResult<String> {
        let transition = self
            .inner
            .step(decision_id, action_index)
            .map_err(runtime_error)?;
        to_json(&transition)
    }

    fn pack_hash(&self) -> PyResult<String> {
        self.inner
            .pack_hash()
            .map(str::to_owned)
            .map_err(runtime_error)
    }

    #[staticmethod]
    fn engine_build() -> &'static str {
        env!("HEARTH_ENGINE_BUILD")
    }

    #[staticmethod]
    fn observation_schema_version() -> u32 {
        hearth_env::OBSERVATION_SCHEMA_VERSION
    }

    fn card_ids(&self) -> PyResult<Vec<String>> {
        self.inner.card_ids().map_err(runtime_error)
    }

    fn card_catalog_json(&self) -> PyResult<String> {
        to_json(&self.inner.card_catalog().map_err(runtime_error)?)
    }

    fn replay_json(&self) -> PyResult<String> {
        to_json(&self.inner.replay().map_err(runtime_error)?)
    }

    fn experiment(&self, seed: u64, cards: Vec<String>, extra_mana: u8) -> PyResult<Self> {
        Ok(Self {
            inner: self
                .inner
                .experiment(seed, &cards, extra_mana)
                .map_err(runtime_error)?,
        })
    }

    /// `guesses` pairs an entity reference from the observation's `hidden`
    /// list with the card to suppose there.
    #[pyo3(signature = (seed, guesses = Vec::new()))]
    fn fork(&self, seed: u64, guesses: Vec<(u16, String)>) -> PyResult<Self> {
        let guesses: Vec<_> = guesses
            .into_iter()
            .map(|(entity, card)| (hearth_env::EntityRef(entity), card))
            .collect();
        Ok(Self {
            inner: self.inner.fork(seed, &guesses).map_err(runtime_error)?,
        })
    }

    /// Training only: the true card behind each entry of the current
    /// observation's `hidden` list.
    fn hidden_faces(&self) -> PyResult<Vec<String>> {
        self.inner.hidden_faces().map_err(runtime_error)
    }
}

#[pymodule]
fn _native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<PyHearthEnv>()?;
    module.add_function(wrap_pyfunction!(validate_expert_label_json, module)?)?;
    module.add_function(wrap_pyfunction!(teacher_system_prompt, module)?)?;
    Ok(())
}

#[pyfunction]
fn validate_expert_label_json(request_json: &str, answer_json: &str) -> PyResult<String> {
    let request = serde_json::from_str(request_json).map_err(runtime_error)?;
    to_json(
        &hearth_llm::DecisionRequest::validate_answer(&request, answer_json)
            .map_err(runtime_error)?,
    )
}

#[pyfunction]
fn teacher_system_prompt() -> &'static str {
    hearth_llm::DecisionRequest::system_prompt()
}
