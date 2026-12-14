from pydantic import BaseModel


def get_field_type[T](model: type[BaseModel], field_name: str, expected_base: type[T]) -> type[T]:
    annotation = model.model_fields[field_name].annotation
    if isinstance(annotation, type) and issubclass(annotation, expected_base):
        return annotation
    msg = f'{model.__name__}.{field_name} must be a subclass of {expected_base.__name__}'
    raise TypeError(msg)
