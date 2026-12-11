#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2026 Element Creations, Ltd
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#
from typing import Any, ClassVar, Generic, Iterable, TypeVar

import attr

T = TypeVar("T")


@attr.s(auto_attribs=True, slots=True, frozen=True)
class FiniteCofiniteSet(Generic[T]):
    """
    Either a finite set of T, or a cofinite set of T.
    'Cofinite' means that the set is infinite except a few known values
    (the complement, i.e. the opposite, of the set is finite).

    So put into other words, this is either:
        - a set of specified values
        - a set of everything _except_ some specified values

    https://en.wikipedia.org/wiki/Cofiniteness

    Used to implement a 'finite-cofinite algebra', where the following operations
    are supported and give precise results:
        - querying if an element is in the set
        - union
        - intersection
        - inversion (negation)
    """

    ALL: ClassVar["FiniteCofiniteSet[Any]"]
    """
    The universal set. A cofinite set with all values.
    """

    NONE: ClassVar["FiniteCofiniteSet[Any]"]
    """
    The empty set. A finite set of no values.
    """

    values: frozenset[T]
    """
    The specific values that this:
        - finite set contains; or
        - cofinite set does _not_ contain.
    """

    negated: bool
    """
    If true, this is a cofinite set.
    That means you can think of this set being 'negated';
    containing all values _except_ those in `values`.
    """

    @staticmethod
    def of(values: Iterable[T]) -> "FiniteCofiniteSet[T]":
        """
        Create a finite set.
        """
        return FiniteCofiniteSet(values=frozenset(values), negated=False)

    @staticmethod
    def all_except(values: Iterable[T]) -> "FiniteCofiniteSet[T]":
        """
        Create a cofinite set.
        """
        return FiniteCofiniteSet(values=frozenset(values), negated=True)

    def __bool__(self) -> bool:
        return bool(self.negated) or bool(self.values)

    def __and__(self, other: "FiniteCofiniteSet[T]") -> "FiniteCofiniteSet[T]":
        """
        Intersect two sets.
        """
        if self.negated:
            if other.negated:
                return FiniteCofiniteSet(
                    # We exclude everything that is excluded from one set
                    values=self.values | other.values,
                    negated=True,
                )
            else:
                # `self` is negated, but `other` is not
                # In that case, everything in `other` is allowed to exist, unless
                # `self` explicitly removed it
                return FiniteCofiniteSet(
                    values=other.values - self.values,
                    negated=False,
                )
        else:
            if other.negated:
                # `other` is negated, but `self` is not
                # In that case, everything in `self` is allowed to exist, unless
                # `other` explicitly removed it
                return FiniteCofiniteSet(
                    values=self.values - other.values,
                    negated=False,
                )
            else:
                return FiniteCofiniteSet(
                    values=self.values & other.values,
                    negated=False,
                )

    def __invert__(self) -> "FiniteCofiniteSet[T]":
        """
        Invert the set.
        """
        return FiniteCofiniteSet(values=self.values, negated=not self.negated)

    def __or__(self, other: "FiniteCofiniteSet[T]") -> "FiniteCofiniteSet[T]":
        """
        Union two sets.
        """
        # Easiest is just to apply de Morgan's law
        # Inversion is relatively light on allocations so this shouldn't be too expensive,
        # compared to implementing the operation directly
        return ~(~self & ~other)

    def __contains__(self, needle: T) -> bool:
        """
        Does the set contain a certain value?
        """
        if self.negated:
            return needle not in self.values
        else:
            return needle in self.values

    def __sub__(self, other: "FiniteCofiniteSet[T]") -> "FiniteCofiniteSet[T]":
        """
        Return the difference between two sets.

        The resultant set will contain all values in `self` that are not in `other`.
        """
        return self & ~other

    def finite_values(self) -> frozenset[T] | None:
        """
        For finite sets: returns the finite set of matching values.

        For cofinite sets: returns `None`.
        """
        if self.negated:
            return None
        else:
            return self.values


FiniteCofiniteSet.ALL = FiniteCofiniteSet(values=frozenset(), negated=True)
FiniteCofiniteSet.NONE = FiniteCofiniteSet(values=frozenset(), negated=False)
