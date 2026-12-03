"""Request-scoped role membership helpers."""
_ROLE_CACHE_ATTR = "_almiic_role_names_cache"

def get_user_role_names(user):
    """Load role names once on this authenticated User instance per request."""
    if not user or not getattr(user, "is_authenticated", False):
        return frozenset()
    cached = getattr(user, _ROLE_CACHE_ATTR, None)
    if cached is None:
        cached = frozenset(user.roles.values_list("name", flat=True))
        setattr(user, _ROLE_CACHE_ATTR, cached)
    return cached

def has_role(user, role_name):
    return role_name in get_user_role_names(user)

def has_any_role(user, role_names):
    return not get_user_role_names(user).isdisjoint(role_names)
