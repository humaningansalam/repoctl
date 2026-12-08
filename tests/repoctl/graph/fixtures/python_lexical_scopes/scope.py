def target():
    return 1

def other():
    return 2

class Factory:
    pass

def call_class():
    return Factory()

class ClassComprehension:
    def target():
        return 9
    values = [target() for _ in (1,)]

class EarlyClassSuite:
    value = later_class_target()

def later_class_target():
    return 10

f = target
handler = target

def call_alias():
    return f()

def outer():
    def inner():
        return target()
    inner: object
    return inner()

def shadowed(target):
    return target()

def comprehension_shadow(values):
    return [target() for target in values]

def comprehension_direct(values):
    return [target() for value in values]

def call_before_alias():
    target()
    target = other

def call_before_definition():
    inner()
    def inner():
        return 1

def comprehension_assignment():
    [f := other for _ in ()]
    return f()

def comprehension_assignment_target(box, values):
    return [box.items[0] for box.items[target()] in values]

def pattern_assignment(value):
    match value:
        case {'handler': handler}:
            pass
    return handler()

def conditional_definition():
    if False:
        def hidden():
            return 1
    return hidden()

def deleted_target():
    return 3

del deleted_target

def call_deleted_target():
    return deleted_target()

early_alias = later_target

def later_target():
    return 4

def call_early_alias():
    return early_alias()

def replace_target(function):
    return other

@replace_target
def decorated_target():
    return 5

def call_decorated_target():
    return decorated_target()

def annotation_only():
    value: target()

def annotated_unbound():
    target: object
    return target()

def annotation_target(items):
    items[target()]: int

def generator_lazy():
    return (target() for _ in (1,))

def generator_iterable():
    return (value for value in target())

def recursive(value):
    if value:
        return recursive(value - 1)
    return 0

def outer_default():
    def inner(value=target()):
        return value
    return inner

def outer_self_default():
    def inner(value=inner()):
        return value
    return inner

def outer_lambda_default():
    handler = lambda value=target(): value
    return handler

def walrus_definition():
    def local_target():
        return 11
    def local_other():
        return 12
    def install(value=(local_target := local_other)):
        return value
    return local_target()

def walrus_comprehension():
    def local_target():
        return 13
    def local_other():
        return 14
    [(local_target := local_other) for _ in (1,)]
    return local_target()

def install_global():
    global installed_target
    def installed_target():
        return 6

def call_installed_target():
    return installed_target()

def nonlocal_rebinding():
    def installer():
        nonlocal selected
        def selected():
            return 7

    def selected():
        return 8

    installer()
    return selected()

class ClassGlobalBindings:
    global installed_alias, installed_import, installed_function
    installed_alias = target
    from dependency import remote_target as installed_import
    def installed_function():
        return 15

    installed_value = installed_alias()

def call_class_global_alias():
    return installed_alias()

def call_class_global_import():
    return installed_import()

def call_class_global_function():
    return installed_function()

def class_nonlocal_rebinding():
    def selected():
        return 20
    class Installer:
        nonlocal selected
        def selected():
            return 21
        value = selected()
    return Installer.value

class FutureClassLocal:
    value = target()
    target = other

def outer_previous_default():
    def selected():
        return 16
    def selected(value=selected()):
        return value
    return selected

class ClassTimeline:
    def selected():
        return 17
    value = selected()
    def selected():
        return 18

class StaticCaller:
    def target(self):
        return 19
    @staticmethod
    def caller(self):
        return self.target()

annotated_alias: object = target
annotated_alias: object

def call_annotated_alias():
    return annotated_alias()

def decorator_factory():
    return lambda function: function

def direct_decorator(value):
    return value

def outer_direct_decorator():
    @direct_decorator
    def inner():
        return 1
    return inner

def outer_class_decorator():
    @direct_decorator
    class Inner:
        pass
    return Inner

def outer_class_suite():
    class Inner:
        value = target()
    return Inner

def outer_decorator():
    @decorator_factory()
    def inner():
        return 1
    return inner()

class Flow:
    def target(self):
        return 1

    def outer(self):
        def closure():
            return self.target()
        def shadowed(self):
            return self.target()
        return closure()

class NamedReceiver:
    def target(instance):
        return 1
    def caller(instance):
        return instance.target()

class NonReceiverSelf:
    def target(receiver):
        return 1
    def caller(receiver, self):
        return self.target()

class WrappedStatic:
    def target(instance):
        return 1
    def caller(receiver):
        return receiver.target()
    caller = staticmethod(caller)
