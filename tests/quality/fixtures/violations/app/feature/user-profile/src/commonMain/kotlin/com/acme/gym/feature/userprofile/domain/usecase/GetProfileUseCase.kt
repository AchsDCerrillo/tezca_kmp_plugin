package com.acme.gym.feature.userprofile.domain.usecase

import com.acme.gym.feature.userprofile.domain.model.Profile
import com.acme.gym.feature.userprofile.domain.repository.ProfileRepository

class GetProfileUseCase(private val repository: ProfileRepository) {
    suspend operator fun invoke(): Profile? = repository.profile()

    suspend fun refresh(): Profile? = repository.profile()
}
