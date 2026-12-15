return {
    api_version = 1,
    module_type = "keyword",
    id = "conditional_charge",
    name = "Conditional Charge",
    rules = {
        can_attack_while_exhausted = function(ctx, self, current, defender)
            local player = ctx:player(ctx:controller(self))
            return current or player.weapon ~= nil
        end,
    },
}
