package com.acme.fit.workouts.data

import org.koin.core.context.startKoin

public class WorkoutDto(public val id: Long)

internal fun leak() = startKoin { }
