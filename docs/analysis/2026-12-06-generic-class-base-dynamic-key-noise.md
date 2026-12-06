# Generic class-base dynamic-key noise refinement (2026-12-06)

## Scope

`python_mapping_dynamic_keys` rows are for runtime container subscripts whose mapping/sequence nature cannot be lexically distinguished. A parameterized class base such as `class Child(Base[T])` is class-parameterization syntax, not an instance container lookup, when `Base` is a module-local generic-capable class.

This change excludes only the outer base subscript when the receiver is a module-local class that:

- is defined before use in the same module;
- directly defines `__class_getitem__`, directly inherits `Generic`, or inherits from an earlier module-local generic-capable class;
- is not lexically rebound at module scope; and
- is used from another module-level class, not a nested scope where a parameter or local binding can shadow it.

Nested type arguments remain independently visible: `class Child(Base[registry[key]])` still emits a row for `registry[key]`.

## Conservative boundary

Rows remain for unknown receivers, non-generic local classes, imported classes whose generic capability is not lexically visible, module-level or `global` rebinding, explicit or inherited custom metaclasses, nested scopes, and runtime base expressions such as `registry[key]`. Only direct standard-library `abc.ABC` base evidence is treated as metaclass-safe; mutation of imported module bindings remains outside the lexical model. Assignment-based `__class_getitem__` bindings and imported user-defined generic classes are not inferred.

This suppresses no defect finding and weakens no specification. It is a finite lexical row-classification refinement only, not a correctness, adequacy, precision, recall, or defect-absence claim.
