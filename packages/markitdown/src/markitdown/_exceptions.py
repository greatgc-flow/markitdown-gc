from typing import Optional, List, Any

MISSING_DEPENDENCY_MESSAGE = """{converter} recognized the input as a potential {extension} file, but the dependencies needed to read {extension} files have not been installed. To resolve this error, include the optional dependency [{feature}] or [all] when installing MarkItDown. For example:

* pip install 'markitdown-gc[{feature}]'
* pip install 'markitdown-gc[all]'
* pip install 'markitdown-gc[{feature}, ...]'
* etc."""


class MarkItDownException(Exception):
    """
    Base exception class for MarkItDown.
    """

    pass


class MissingDependencyException(MarkItDownException):
    """
    Converters shipped with MarkItDown may depend on optional
    dependencies. This exception is thrown when a converter's
    convert() method is called, but the required dependency is not
    installed. This is not necessarily a fatal error, as the converter
    will simply be skipped (an error will bubble up only if no other
    suitable converter is found).

    Error messages should clearly indicate which dependency is missing.
    """

    pass


class UnsupportedFormatException(MarkItDownException):
    """
    Thrown when no suitable converter was found for the given file.
    """

    pass


class FailedConversionAttempt(object):
    """
    Represents a single attempt to convert a file.
    """

    def __init__(self, converter: Any, exc_info: Optional[tuple] = None):
        self.converter = converter
        self.exc_info = exc_info


class FileConversionException(MarkItDownException):
    """
    Thrown when a suitable converter was found, but the conversion
    process fails for any reason.
    """

    def __init__(
        self,
        message: Optional[str] = None,
        attempts: Optional[List[FailedConversionAttempt]] = None,
    ):
        self.attempts = attempts

        if message is None:
            if attempts is None:
                message = "File conversion failed."
            else:
                message = f"File conversion failed after {len(attempts)} attempts:"
                first = next((a for a in attempts if a.exc_info is not None), None)
                if first is not None:
                    cause = " ".join(str(first.exc_info[1]).splitlines())
                    message += f" {type(first.converter).__name__}: {first.exc_info[0].__name__}: {cause}"
                message += "\n"
                for attempt in attempts:
                    if attempt.exc_info is None:
                        message += f" -  {type(attempt.converter).__name__} provided no execution info."
                    else:
                        message += f" - {type(attempt.converter).__name__} threw {attempt.exc_info[0].__name__} with message: {attempt.exc_info[1]}\n"

                        if isinstance(attempt.exc_info[1], UnicodeDecodeError):
                            message += (
                                "The charset may have been automatically guessed incorrectly. "
                                "If you didn't specify the charset, please retry with an explicitly defined one.\n"
                            )

        super().__init__(message)


class _LocalReview(Exception):
    """An input needs separate handling before it can be published as complete."""

    def __init__(self, reason, *, member=None, detail=None, members=None):
        super().__init__(reason)
        self.reason = reason
        self.member = member
        self.detail = detail
        self.members = members
